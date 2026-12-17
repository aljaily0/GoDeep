"""Opt-in Redis / Sentinel TLS in distributed_runtime.redis_client (no Docker, no Redis needed)."""
import sys
import types

import pytest

from app import distributed_runtime

TLS_ENV = ("REDIS_TLS", "REDIS_TLS_CA_FILE", "REDIS_TLS_CERT_FILE", "REDIS_TLS_KEY_FILE", "REDIS_TLS_CHECK_HOSTNAME")


@pytest.fixture
def calls(monkeypatch):
    rec = {}

    class FakeMaster:
        pass

    class FakeSentinel:
        def __init__(self, nodes, **kwargs):
            rec["sentinel_kwargs"] = kwargs

        def master_for(self, name, **kwargs):
            rec["master_kwargs"] = kwargs
            return FakeMaster()

    class FakeRedis:
        @staticmethod
        def from_url(url, **kwargs):
            rec["url"] = url
            rec["url_kwargs"] = kwargs
            return object()

    redis_module = types.ModuleType("redis")
    sentinel_module = types.ModuleType("redis.sentinel")
    sentinel_module.Sentinel = FakeSentinel
    redis_module.sentinel = sentinel_module
    redis_module.Redis = FakeRedis
    monkeypatch.setitem(sys.modules, "redis", redis_module)
    monkeypatch.setitem(sys.modules, "redis.sentinel", sentinel_module)
    for name in TLS_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("REDIS_SENTINEL_NODES", raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    return rec


def _sentinel_env(monkeypatch):
    monkeypatch.setenv("REDIS_SENTINEL_NODES", "s1:26379,s2:26380")
    monkeypatch.setenv("REDIS_SENTINEL_PASSWORD", "sp")
    monkeypatch.setenv("REDIS_PASSWORD", "rp")


def _no_tls_keys(kwargs):
    return not any(k.startswith("ssl") for k in kwargs)


def test_default_off_sentinel_unchanged(calls, monkeypatch):
    _sentinel_env(monkeypatch)
    distributed_runtime.redis_client()
    assert calls["sentinel_kwargs"]["sentinel_kwargs"] == {"password": "sp"}
    assert _no_tls_keys(calls["sentinel_kwargs"]) and _no_tls_keys(calls["master_kwargs"])


def test_default_off_url_unchanged(calls):
    distributed_runtime.redis_client()
    assert calls["url"] == "redis://redis:6379/0"
    assert _no_tls_keys(calls["url_kwargs"])


def test_false_value_keeps_tls_off(calls, monkeypatch):
    monkeypatch.setenv("REDIS_TLS", "false")
    distributed_runtime.redis_client()
    assert _no_tls_keys(calls["url_kwargs"])


def test_sentinel_tls_everywhere(calls, monkeypatch, tmp_path):
    ca = tmp_path / "ca.crt"
    ca.write_text("x")
    _sentinel_env(monkeypatch)
    monkeypatch.setenv("REDIS_TLS", "1")
    monkeypatch.setenv("REDIS_TLS_CA_FILE", str(ca))
    distributed_runtime.redis_client()
    expected = {"ssl": True, "ssl_ca_certs": str(ca), "ssl_cert_reqs": "required", "ssl_check_hostname": True}
    sk = calls["sentinel_kwargs"]
    assert sk["sentinel_kwargs"] == {"password": "sp", **expected}
    for key, value in expected.items():
        assert sk[key] == value
        assert calls["master_kwargs"][key] == value
    assert calls["master_kwargs"]["password"] == "rp"
    assert "ssl_certfile" not in calls["master_kwargs"]


def test_url_mode_tls_upgrades_scheme_and_client_cert(calls, monkeypatch, tmp_path):
    files = {n: tmp_path / n for n in ("ca.crt", "tls.crt", "tls.key")}
    for f in files.values():
        f.write_text("x")
    monkeypatch.setenv("REDIS_TLS", "true")
    monkeypatch.setenv("REDIS_TLS_CA_FILE", str(files["ca.crt"]))
    monkeypatch.setenv("REDIS_TLS_CERT_FILE", str(files["tls.crt"]))
    monkeypatch.setenv("REDIS_TLS_KEY_FILE", str(files["tls.key"]))
    distributed_runtime.redis_client()
    kw = calls["url_kwargs"]
    assert calls["url"] == "rediss://redis:6379/0"
    assert kw["ssl"] is True and kw["ssl_cert_reqs"] == "required" and kw["ssl_check_hostname"] is True
    assert kw["ssl_certfile"] == str(files["tls.crt"]) and kw["ssl_keyfile"] == str(files["tls.key"])
    assert kw["decode_responses"] is True


def test_hostname_check_can_be_disabled_explicitly(calls, monkeypatch, tmp_path):
    ca = tmp_path / "ca.crt"
    ca.write_text("x")
    monkeypatch.setenv("REDIS_TLS", "on")
    monkeypatch.setenv("REDIS_TLS_CA_FILE", str(ca))
    monkeypatch.setenv("REDIS_TLS_CHECK_HOSTNAME", "false")
    distributed_runtime.redis_client()
    assert calls["url_kwargs"]["ssl_check_hostname"] is False


@pytest.mark.parametrize("sentinel", [False, True])
def test_missing_ca_fails_closed(calls, monkeypatch, tmp_path, sentinel):
    if sentinel:
        _sentinel_env(monkeypatch)
    monkeypatch.setenv("REDIS_TLS", "1")
    with pytest.raises(ValueError, match="REDIS_TLS_CA_FILE"):
        distributed_runtime.redis_client()
    monkeypatch.setenv("REDIS_TLS_CA_FILE", str(tmp_path / "missing.crt"))
    with pytest.raises(ValueError, match="REDIS_TLS_CA_FILE"):
        distributed_runtime.redis_client()
    assert "url" not in calls and "master_kwargs" not in calls


def test_incomplete_client_cert_pair_fails_closed(calls, monkeypatch, tmp_path):
    ca = tmp_path / "ca.crt"
    ca.write_text("x")
    monkeypatch.setenv("REDIS_TLS", "1")
    monkeypatch.setenv("REDIS_TLS_CA_FILE", str(ca))
    monkeypatch.setenv("REDIS_TLS_CERT_FILE", str(ca))
    with pytest.raises(ValueError, match="together"):
        distributed_runtime.redis_client()
