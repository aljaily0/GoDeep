from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.observability import PrometheusMiddleware, metrics_response

mini_app = FastAPI()
mini_app.add_middleware(PrometheusMiddleware)

@mini_app.get("/ping")
def ping():
    return {"ok": True}

@mini_app.get("/metrics")
def metrics():
    return metrics_response()

client = TestClient(mini_app)

def test_middleware_records_request_metrics():
    response = client.get("/ping")
    assert response.status_code == 200
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "ai_business_os_http_requests_total" in metrics.text
    assert 'route="/ping"' in metrics.text
