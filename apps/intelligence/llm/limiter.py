"""Concurrency limiter shared by every process that calls the LLM gateway (R22).

Redis holds a sorted set of lease expiry times, so a crashed worker cannot leak a slot for longer than the lease.
If Redis is unreachable the limiter degrades to a per-process semaphore: intelligence fails open (R2), it never blocks
or raises into trading code.
"""
import math
import threading
import time
import uuid
from contextlib import contextmanager

from django.conf import settings

from .base import LlmError

# The platform Redis refuses scripts (EVAL/EVALSHA) for this app, so the slot is taken with an optimistic transaction:
# WATCH the set, count live leases, and only then MULTI/EXEC the add. If another process changed the set in between,
# EXEC aborts (WatchError) and the attempt is repeated, so at most `max` live leases can ever exist.
_MAX_TRANSACTION_RETRIES = 8


class LlmBusy(LlmError):
    """No slot became free within the wait budget; the caller falls back (R2)."""


class ConcurrencyLimiter:
    def __init__(self, name, max_concurrency=None, lease_seconds=None, redis_client=None, sleep=time.sleep,
                 clock=time.monotonic):
        self.key = f"{getattr(settings, 'REDIS_KEY_PREFIX', '')}intelligence:llm-slots:{name}"
        self.max = max(1, int(max_concurrency or getattr(settings, "INTELLIGENCE_LLM_MAX_CONCURRENCY", 3)))
        self.lease = float(lease_seconds or float(getattr(settings, "INTELLIGENCE_LLM_TIMEOUT_SECONDS", 60)) * 2 + 30)
        self._redis = redis_client
        self._redis_failed = False
        self._local = threading.BoundedSemaphore(self.max)
        self._sleep = sleep
        self._clock = clock

    def _client(self):
        if self._redis_failed:
            return None
        if self._redis is None:
            try:
                import redis

                self._redis = redis.Redis.from_url(getattr(settings, "REDIS_URL", "redis://localhost:6379/0"),
                                                   socket_connect_timeout=1, socket_timeout=1)
            except Exception:
                self._redis_failed = True
                return None
        return self._redis

    def _try_redis(self, token):
        client = self._client()
        if client is None:
            return None
        try:
            return self._acquire(client, token)
        except Exception:
            self._redis_failed = True  # stay local for this process; a restart retries Redis
            return None

    def _acquire(self, client, token):
        import redis

        for _attempt in range(_MAX_TRANSACTION_RETRIES):
            now = time.time()
            with client.pipeline() as pipe:
                try:
                    pipe.watch(self.key)
                    if pipe.zcount(self.key, f"({now}", "+inf") >= self.max:  # live leases only
                        pipe.unwatch()
                        return False
                    pipe.multi()
                    pipe.zremrangebyscore(self.key, "-inf", now)
                    pipe.zadd(self.key, {token: now + self.lease})
                    pipe.expire(self.key, int(math.ceil(self.lease)) + 5)
                    pipe.execute()
                    return True
                except redis.WatchError:
                    continue  # another process took or freed a slot meanwhile: look again
        return False  # heavy contention: treated as busy, the caller keeps trying until its deadline

    @contextmanager
    def slot(self, wait_seconds=30.0):
        token = uuid.uuid4().hex
        deadline = self._clock() + wait_seconds
        via_redis = False
        while True:
            taken = self._try_redis(token)
            if taken is None:  # Redis unavailable: per-process limit
                if not self._local.acquire(timeout=max(0.0, deadline - self._clock())):
                    raise LlmBusy("LLM concurrency limit reached")
                break
            if taken:
                via_redis = True
                break
            if self._clock() >= deadline:
                raise LlmBusy("LLM concurrency limit reached")
            self._sleep(0.2)
        try:
            yield
        finally:
            if via_redis:
                try:
                    self._client().zrem(self.key, token)
                except Exception:
                    pass  # the lease expires on its own
            else:
                self._local.release()
