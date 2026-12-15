"""CORS: Idempotency-Key must pass the preflight; correlation/replay headers must be readable cross-origin."""
from fastapi.testclient import TestClient

from app.api import app
from app.config import settings


def test_preflight_allows_idempotency_key_and_exposes_correlation_headers():
    origin = settings.cors_origins.split(",")[0].strip()
    client = TestClient(app)   # no lifespan: no scheduler thread
    r = client.options("/api/v1/organizations/1/tasks", headers={
        "Origin": origin, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type,idempotency-key"})
    assert r.status_code == 200
    allowed = {h.strip().lower() for h in r.headers["access-control-allow-headers"].split(",")}
    assert {"authorization", "content-type", "idempotency-key"} <= allowed
    actual = client.get("/health/live", headers={"Origin": origin})
    exposed = {h.strip().lower() for h in actual.headers.get("access-control-expose-headers", "").split(",")}
    assert {"x-correlation-id", "idempotent-replay"} <= exposed


def test_preflight_from_unlisted_origin_and_unlisted_header_is_refused():
    client = TestClient(app)
    r = client.options("/api/v1/organizations/1/tasks", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "idempotency-key"})
    assert r.status_code == 400 and "access-control-allow-origin" not in r.headers
    origin = settings.cors_origins.split(",")[0].strip()
    r = client.options("/api/v1/organizations/1/tasks", headers={
        "Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-evil"})
    assert r.status_code == 400
