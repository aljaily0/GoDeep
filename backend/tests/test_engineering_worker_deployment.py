"""Deployment contract for the engineering recovery worker (owner-approved 2026-12-24). The Docker socket is
root-equivalent, so these tests pin WHERE it may appear and the hardening around it. Static checks of the compose files;
nothing is started."""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
FILES = ["docker-compose.yml", "docker-compose.app-ha.yml"]
SOCKET = "/var/run/docker.sock"


def services(name):
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))["services"]


@pytest.mark.parametrize("name", FILES)
def test_only_the_engineering_worker_mounts_the_docker_socket(name):
    holders = [s for s, d in services(name).items() if any(SOCKET in str(v) for v in d.get("volumes", []))]
    assert holders == ["engineering-worker"]


@pytest.mark.parametrize("name", FILES)
def test_the_worker_is_hardened_and_opt_in(name):
    w = services(name)["engineering-worker"]
    assert w["profiles"] == ["engineering"]                                   # never started by a default `up`
    assert w["cap_drop"] == ["ALL"] and "no-new-privileges:true" in w["security_opt"]
    assert w["read_only"] is True and w["user"] == "app"
    assert w["build"] == {"context": ".", "dockerfile": "backend/Dockerfile.engineering-worker"}   # repo-root context: the image installs aurora/
    assert "privileged" not in w and "pid" not in w and "ports" not in w
    assert w["command"] == ["python", "-m", "app.engineering_worker"]
    env = w["environment"]
    assert env["AURORA_LOCAL_AI_BASE_URL"] == "http://127.0.0.1:11434/v1"   # loopback, validated by config
    assert w["network_mode"] == "service:engineering-ollama"
    repos = [v for v in w["volumes"] if "AURORA_ENGINEERING_REPOS_DIR" in v]
    assert len(repos) == 1 and repos[0].endswith(":ro")                       # source repositories are read-only
    ws = [v for v in w["volumes"] if v.startswith("${AURORA_ENGINEERING_WORKSPACE_DIR")]
    assert ws == ["${AURORA_ENGINEERING_WORKSPACE_DIR}:${AURORA_ENGINEERING_WORKSPACE_DIR}"]   # same path as on the host


@pytest.mark.parametrize("name", FILES)
def test_the_model_listens_on_loopback_only_and_is_pinned_by_the_operator(name):
    o = services(name)["engineering-ollama"]
    assert o["profiles"] == ["engineering"] and "ports" not in o
    assert o["environment"]["OLLAMA_HOST"].startswith("127.0.0.1:")
    assert o["image"].startswith("${AURORA_OLLAMA_IMAGE:?")                  # no floating tag in the file


def test_the_api_image_does_not_get_the_docker_cli():
    api = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    worker = (ROOT / "backend" / "Dockerfile.engineering-worker").read_text(encoding="utf-8")
    assert "docker" not in api.lower().replace("dockerfile", "")
    assert "COPY --from=dockercli /usr/local/bin/docker" in worker and "USER app" in worker
