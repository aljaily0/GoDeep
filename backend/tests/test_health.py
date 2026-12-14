from fastapi.testclient import TestClient
from app.api import app

client = TestClient(app)

def test_liveness_reports_version():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["version"] == "2.53.0"

def test_readiness_checks_database():
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert response.json()["database"] == "ok"
