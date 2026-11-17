"""Redis locking without Lua.

The platform-managed Redis runs the app under an ACL user that may not run scripts (EVAL / EVALSHA are refused, by
policy, permanently). redis-py's ``Lock`` releases with a Lua script, and kombu's Redis transport releases its
"restore unacknowledged messages" mutex through that ``Lock``. Every release therefore failed with NoPermissionError:
an "Error in timer" in every worker, and a mutex that stayed held until it expired (5 minutes), during which messages
of a crashed worker were not restored.

This module gives the same guarantees with plain commands:

* acquire: ``SET key token NX PX ttl`` -- atomic, only one owner, expires on its own;
* release: ``WATCH key`` / ``GET key`` / ``MULTI`` / ``DEL key`` / ``EXEC`` -- an optimistic transaction that deletes
  the key only if it still holds our token; if the key changed in between, EXEC aborts and nothing is deleted.

``install_kombu_lua_free_mutex`` swaps kombu's module-level ``Mutex`` for :func:`lua_free_mutex`, keeping kombu's
ack emulation (a crashed worker's messages are restored after the visibility timeout) fully working.
"""
from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_installed = False


def _key_arg(client, command, name):
    """The key argument to send with ``command`` so that it reaches the same physical key on any client.

    kombu's prefixed client adds its ``global_keyprefix`` to some commands only (SET, DEL and WATCH, but not GET), so
    for the others the prefix is added here. Asking the client keeps this right if kombu changes its lists.
    """
    prefix = getattr(client, "global_keyprefix", "") or ""
    if not prefix:
        return name
    prefixed = set(getattr(client, "PREFIXED_SIMPLE_COMMANDS", ())) | set(getattr(client, "PREFIXED_COMPLEX_COMMANDS", {}))
    return name if command in prefixed else f"{prefix}{name}"


def acquire(client, name, ttl_seconds, token=None):
    """Take the lock without waiting. Returns the owner token, or None when someone else holds it."""
    token = token or uuid.uuid4().hex
    taken = client.set(_key_arg(client, "SET", name), token, nx=True, px=max(1, int(float(ttl_seconds) * 1000)))
    return token if taken else None


def release(client, name, token):
    """Delete the lock only if ``token`` still owns it. Returns True when it was released by this call."""
    import redis

    expected = token.encode() if isinstance(token, str) else token
    with client.pipeline() as pipe:
        try:
            pipe.watch(_key_arg(pipe, "WATCH", name))
            current = pipe.get(_key_arg(pipe, "GET", name))
            if current != expected:
                pipe.unwatch()
                return False  # expired, or taken over by another owner after expiry: not ours to delete
            pipe.multi()
            pipe.delete(_key_arg(pipe, "DEL", name))
            pipe.execute()
            return True
        except redis.WatchError:
            return False  # changed between GET and EXEC: someone else owns it now


class MutexHeld(Exception):
    """Raised when another owner holds the mutex (same contract as kombu's)."""


@contextmanager
def lua_free_mutex(client, name, expire):
    """Drop-in replacement for ``kombu.transport.redis.Mutex`` that never runs a script."""
    token = acquire(client, name, expire)
    if token is None:
        raise _kombu_mutex_held()
    try:
        yield
    finally:
        try:
            release(client, name, token)
        except Exception:  # noqa: BLE001 -- the lock expires on its own; never break the consumer loop
            logger.warning("redis_lock stage=release_failed name=%s", name, exc_info=True)


def _kombu_mutex_held():
    try:
        from kombu.transport.redis import MutexHeld as KombuMutexHeld

        return KombuMutexHeld()
    except Exception:  # noqa: BLE001
        return MutexHeld()


def install_kombu_lua_free_mutex():
    """Make kombu's Redis transport use :func:`lua_free_mutex`. Idempotent; a no-op if kombu changes shape."""
    global _installed
    if _installed:
        return True
    try:
        import kombu.transport.redis as transport
    except Exception:  # noqa: BLE001 -- kombu not importable: nothing to patch
        return False
    if not callable(getattr(transport, "Mutex", None)) or not hasattr(transport, "MutexHeld"):
        logger.error("redis_lock stage=kombu_mutex_missing -- kombu changed; unacked-restore mutex left unpatched")
        return False
    transport.Mutex = lua_free_mutex
    _installed = True
    return True
