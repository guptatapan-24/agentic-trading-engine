"""Redis locks without Lua: the platform Redis refuses EVAL/EVALSHA for this app by policy (17 Nov 2026).

Unit tests use a small in-memory fake. ``test_against_a_real_redis_that_refuses_scripts`` runs the same checks
against a real Redis when ``REDIS_ACL_TEST_URL`` points at a user created with ``-@scripting``, e.g.
``docker run -p 6391:6379 redis:7.2-alpine redis-server --user default off --user app on '>pw' '~*' '&*' '+@all'
'-@scripting'`` and ``REDIS_ACL_TEST_URL=redis://app:pw@127.0.0.1:6391/0``.
"""
import os
import time

import pytest
import redis

from apps.core import redis_locks


class FakePipe:
    def __init__(self, store):
        self.store, self.version, self.queued = store, None, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def watch(self, key):
        self.version = self.store.versions.get(key, 0)
        self.key = key

    def unwatch(self):
        self.version = None

    def get(self, key):
        return self.store.data.get(key)

    def multi(self):
        self.queued = []

    def delete(self, key):
        self.queued.append(key)

    def execute(self):
        if self.store.versions.get(self.key, 0) != self.version:
            raise redis.WatchError("changed")
        for key in self.queued:
            self.store.data.pop(key, None)
            self.store.versions[key] = self.store.versions.get(key, 0) + 1


class FakeRedis:
    def __init__(self):
        self.data, self.versions = {}, {}

    def eval(self, *a, **k):
        raise redis.exceptions.NoPermissionError("no permissions to run the 'eval' command")

    evalsha = eval

    def set(self, key, value, nx=False, px=None):
        if nx and key in self.data:
            return None
        self.data[key] = value.encode()
        self.versions[key] = self.versions.get(key, 0) + 1
        return True

    def pipeline(self):
        return FakePipe(self)


def test_only_one_owner_and_release_frees_it():
    client = FakeRedis()
    token = redis_locks.acquire(client, "m", 30)
    assert token and redis_locks.acquire(client, "m", 30) is None
    assert redis_locks.release(client, "m", token) is True
    assert "m" not in client.data and redis_locks.acquire(client, "m", 30)


def test_a_previous_owner_never_deletes_the_current_owners_lock():
    client = FakeRedis()
    client.data["m"] = b"new-owner"
    assert redis_locks.release(client, "m", "old-owner") is False
    assert client.data["m"] == b"new-owner"


def test_a_change_between_get_and_exec_aborts_the_delete():
    client = FakeRedis()
    token = redis_locks.acquire(client, "m", 30)
    pipe = FakePipe(client)
    real_get = pipe.get

    def racing_get(key):
        value = real_get(key)
        client.versions[key] += 1  # someone touched the key after our WATCH
        return value
    pipe.get = racing_get
    client.pipeline = lambda: pipe
    assert redis_locks.release(client, "m", token) is False
    assert client.data["m"] == token.encode()  # nothing deleted on a changed key


def test_keys_reach_the_same_physical_key_on_a_kombu_prefixed_client():
    class Prefixed:
        global_keyprefix = "tenant:"
        PREFIXED_SIMPLE_COMMANDS = ["SET"]
        PREFIXED_COMPLEX_COMMANDS = {"DEL": {}, "WATCH": {}}

    client = Prefixed()
    # commands kombu prefixes itself get the bare name; GET (not prefixed by kombu) gets the prefix added here
    assert redis_locks._key_arg(client, "SET", "m") == "m"
    assert redis_locks._key_arg(client, "WATCH", "m") == "m"
    assert redis_locks._key_arg(client, "GET", "m") == "tenant:m"
    assert redis_locks._key_arg(FakeRedis(), "GET", "m") == "m"


def test_the_mutex_never_runs_a_script_and_raises_kombus_mutexheld_when_taken():
    from kombu.transport.redis import MutexHeld

    client = FakeRedis()  # eval/evalsha raise, like the platform Redis
    with redis_locks.lua_free_mutex(client, "unacked_mutex", 300):
        with pytest.raises(MutexHeld):
            with redis_locks.lua_free_mutex(client, "unacked_mutex", 300):
                pass
    assert "unacked_mutex" not in client.data


def test_kombu_uses_the_lua_free_mutex_once_celery_is_configured():
    import config.celery  # noqa: F401 -- installs it at import
    import kombu.transport.redis as transport

    assert transport.Mutex is redis_locks.lua_free_mutex


@pytest.mark.skipif(not os.getenv("REDIS_ACL_TEST_URL"), reason="needs a real Redis that refuses scripts")
def test_against_a_real_redis_that_refuses_scripts():
    import kombu.transport.redis as transport
    from urllib.parse import urlsplit

    url = urlsplit(os.environ["REDIS_ACL_TEST_URL"])
    client = transport.PrefixedStrictRedis(host=url.hostname, port=url.port, username=url.username,
                                           password=url.password, global_keyprefix="acltest:")
    raw = redis.Redis(host=url.hostname, port=url.port, username=url.username, password=url.password)
    with pytest.raises(redis.exceptions.NoPermissionError):
        raw.eval("return 1", 0)
    with redis_locks.lua_free_mutex(client, "unacked_mutex", 30):
        assert raw.exists("acltest:unacked_mutex") == 1
    assert raw.exists("acltest:unacked_mutex") == 0
    token = redis_locks.acquire(client, "short", 0.2)
    time.sleep(0.3)
    newer = redis_locks.acquire(client, "short", 30)
    assert redis_locks.release(client, "short", token) is False
    assert raw.get("acltest:short") == newer.encode()
    raw.delete("acltest:short")
