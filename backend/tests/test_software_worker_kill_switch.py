"""Emergency Stop in the software-factory worker (Phase 6 baseline fix): a stopped tenant's runs are never claimed, a
global stop or an unreadable switch claims nothing (fail closed), other tenants are not starved, and a stop that lands
after the claim blocks the Docker test step."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.agent_kernel as ak
import app.software_worker as sw
from app.models import Base, SoftwareProject, SoftwareTask, SoftwareTaskRun


class FakeKernel:
    def __init__(self, scopes):
        self.scopes, self.calls = scopes, []

    def kill_switch_scope(self, db, company_id):
        self.calls.append(company_id)
        v = self.scopes(company_id) if callable(self.scopes) else self.scopes.get(company_id)
        if isinstance(v, Exception):
            raise v
        return v


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(sw, "SessionLocal", Session)
    monkeypatch.setattr(sw, "generate_source_ex",
                        lambda p, t: ("def f():\n    return 1\n", "def test_f():\n    assert True\n", "deterministic", None))
    docker = []
    monkeypatch.setattr(sw, "run_tests", lambda target, **kw: docker.append(target) or
                        {"status": "passed", "tests_executed": True, "passed": 1, "failed": 0})
    db = Session()
    t0 = datetime.now(timezone.utc) - timedelta(minutes=1)
    runs = {}
    for i, company in enumerate((1, 2)):
        p = SoftwareProject(company_id=company, name=f"P{company}", created_by=1)
        db.add(p)
        db.flush()
        t = SoftwareTask(company_id=company, project_id=p.id, title=f"T{company}", created_by=1)
        db.add(t)
        db.flush()
        r = SoftwareTaskRun(company_id=company, project_id=p.id, task_id=t.id, request_id=f"req-{company}", requested_by=1,
                            status="approved_waiting_for_worker", created_at=t0 + timedelta(seconds=i),
                            updated_at=t0 + timedelta(seconds=i))
        db.add(r)
        db.flush()
        runs[company] = r.id
    db.commit()
    db.close()

    def status(company):
        s = Session()
        try:
            return s.get(SoftwareTaskRun, runs[company]).status
        finally:
            s.close()

    def kernel(scopes):
        k = FakeKernel(scopes)
        monkeypatch.setattr(ak, "get_agent_kernel", lambda: k)
        return k

    return {"root": tmp_path / "out", "status": status, "kernel": kernel, "docker": docker, "Session": Session, "runs": runs}


def test_a_stopped_tenant_is_skipped_and_another_tenant_proceeds(env):
    env["kernel"]({1: "tenant"})
    assert sw.process_one(env["root"]) is True
    assert env["status"](1) == "approved_waiting_for_worker"           # never claimed while stopped
    assert env["status"](2) == "completed" and len(env["docker"]) == 1


@pytest.mark.parametrize("scope", ["global", RuntimeError("switch table unreadable")])
def test_a_global_stop_or_an_unreadable_switch_claims_nothing(env, scope):
    env["kernel"](lambda company: scope)
    assert sw.process_one(env["root"]) is False
    assert env["status"](1) == env["status"](2) == "approved_waiting_for_worker"
    assert env["docker"] == []


def test_a_stop_after_the_claim_blocks_the_docker_step(env):
    seen = []

    def scopes(company):
        seen.append(company)
        return None if len(seen) == 1 else "tenant"                    # admitted at claim, stopped before Docker

    env["kernel"](scopes)
    assert sw.process_one(env["root"]) is True
    assert env["docker"] == []                                         # the container never started
    s = env["Session"]()
    run = s.get(SoftwareTaskRun, env["runs"][1])
    s.close()
    assert "kill_switch_active" in run.result_json and '"tests_executed": false' in run.result_json


def test_without_a_stop_the_worker_is_unchanged(env):
    k = env["kernel"]({})
    assert sw.process_one(env["root"]) is True
    assert env["status"](1) == "completed" and len(env["docker"]) == 1 and k.calls == [1, 1]
