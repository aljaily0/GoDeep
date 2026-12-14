import pytest
import sys
import types

from app import distributed_runtime


def test_redis_client_uses_sentinel_when_nodes_configured(monkeypatch):
    calls = {}

    class FakeMaster:
        pass

    class FakeSentinel:
        def __init__(self, nodes, **kwargs):
            calls["nodes"] = nodes
            calls["kwargs"] = kwargs

        def master_for(self, name, **kwargs):
            calls["name"] = name
            calls["master_kwargs"] = kwargs
            return FakeMaster()

    redis_module = types.ModuleType("redis")
    sentinel_module = types.ModuleType("redis.sentinel")
    sentinel_module.Sentinel = FakeSentinel
    redis_module.sentinel = sentinel_module
    monkeypatch.setitem(sys.modules, "redis", redis_module)
    monkeypatch.setitem(sys.modules, "redis.sentinel", sentinel_module)
    monkeypatch.setenv("REDIS_SENTINEL_NODES", "sentinel-a:26379,sentinel-b:26380")
    monkeypatch.setenv("REDIS_SENTINEL_MASTER", "aurora-redis")
    monkeypatch.setenv("REDIS_SENTINEL_PASSWORD", "sentinel-secret")
    monkeypatch.setenv("REDIS_PASSWORD", "redis-secret")

    client = distributed_runtime.redis_client()

    assert isinstance(client, FakeMaster)
    assert calls["nodes"] == [("sentinel-a", 26379), ("sentinel-b", 26380)]
    assert calls["name"] == "aurora-redis"
    assert calls["master_kwargs"]["password"] == "redis-secret"
    assert calls["master_kwargs"]["decode_responses"] is True
    assert calls["kwargs"]["sentinel_kwargs"]["password"] == "sentinel-secret"


def test_redis_client_rejects_malformed_sentinel_node(monkeypatch):
    monkeypatch.setenv("REDIS_SENTINEL_NODES", "missing-port")
    with pytest.raises(ValueError, match="invalid Redis Sentinel node"):
        distributed_runtime.redis_client()


def test_redis_client_keeps_legacy_url_mode(monkeypatch):
    calls = {}

    class FakeRedis:
        @staticmethod
        def from_url(url, **kwargs):
            calls["url"] = url
            calls["kwargs"] = kwargs
            return object()

    redis_module = types.ModuleType("redis")
    redis_module.Redis = FakeRedis
    monkeypatch.setitem(sys.modules, "redis", redis_module)
    monkeypatch.delenv("REDIS_SENTINEL_NODES", raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://:legacy-secret@redis:6379/0")

    distributed_runtime.redis_client()

    assert calls["url"] == "redis://:legacy-secret@redis:6379/0"
    assert calls["kwargs"]["decode_responses"] is True
    assert calls["kwargs"]["health_check_interval"] == 30
