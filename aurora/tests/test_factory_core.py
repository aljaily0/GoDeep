"""Software factory kernel (Increment B): stations, capability registry, workflow DAG, lifecycle/job state machines, station
status derivation and traceability. Pure logic; no database, no network."""
from datetime import datetime, timezone

import pytest

from aurora.factory import families, lifecycle, stations, trace, workflow
from aurora.factory.workflow import WorkflowError, WorkflowTemplate


# --- stations -------------------------------------------------------------------------------------------------------
def test_eighteen_stations_with_unique_ids_phases_and_gates():
    ids = [s.id for s in stations.STATIONS]
    assert ids == [f"S{i:02d}" for i in range(1, 19)]
    assert len({s.key for s in stations.STATIONS}) == 18
    assert {s.id for s in stations.STATIONS if s.human_gate} == {"S07", "S08", "S15", "S16"}
    assert {s.id for s in stations.STATIONS if s.independent} == {"S14"}
    # the independent verification and human gates have no AI producer role
    assert all(s.ai_role is None for s in stations.STATIONS if s.human_gate or s.independent)
    assert stations.station_json(stations.station("S06"))["outputs"] == ["wireframe", "interactive_prototype", "technical_poc"]
    with pytest.raises(KeyError):
        stations.station("S99")


# --- capability registry --------------------------------------------------------------------------------------------
def test_capability_registry_is_honest():
    fam = families.FAMILIES_BY_ID
    # families without a toolchain never claim build/test/deploy
    for fid in ("mobile_application", "desktop_application", "embedded_edge", "jvm_go_rust_dotnet"):
        s = fam[fid].support
        assert s["build"] == s["test"] == s["deploy"] == "no" and fam[fid].limitations
        assert not fam[fid].build_profiles
    # deployment is never executable anywhere (request only or no)
    assert all(f.support["deploy"] in ("request_only", "no") for f in families.FAMILIES)
    # a family may list only execution profiles that exist today
    from aurora.engineering.execution.profiles import PROFILES
    for f in families.FAMILIES:
        assert set(f.build_profiles) <= set(PROFILES), f.id
        assert not set(f.planned_profiles) & set(PROFILES), f.id
        if f.support["build"] in ("yes", "partial"):
            assert f.build_profiles, f.id
    assert families.family_json(fam["web_application"])["support"]["build"] == "planned"
    with pytest.raises(KeyError):
        families.family("cobol")


# --- workflow DAG ---------------------------------------------------------------------------------------------------
def test_shipped_templates_are_valid_dags_in_station_order():
    for t in workflow.TEMPLATES:
        order = workflow.validate(t)
        assert sorted(order) == sorted(t.stations)
        pos = {s: i for i, s in enumerate(order)}
        assert all(pos[a] < pos[b] for a, b in t.edges)
    full = workflow.template("full_product")
    assert workflow.topological_order(full)[:3] == ["S01", "S02", "S03"] and workflow.topological_order(full)[-1] == "S18"
    assert workflow.template_json(full)["max_rework"] == 3
    with pytest.raises(WorkflowError) as e:
        workflow.template("nope")
    assert e.value.code == "unknown_template"


@pytest.mark.parametrize("tpl,code", [
    (WorkflowTemplate("x", "x", (), ()), "empty"),
    (WorkflowTemplate("x", "x", ("S01", "S01"), ()), "duplicate_station"),
    (WorkflowTemplate("x", "x", ("S01", "S99"), ()), "unknown_station"),
    (WorkflowTemplate("x", "x", ("S01", "S02"), (("S01", "S03"),)), "bad_edge"),
    (WorkflowTemplate("x", "x", ("S01", "S02"), (("S01", "S01"),)), "bad_edge"),
    (WorkflowTemplate("x", "x", ("S01", "S02", "S03"), (("S01", "S02"), ("S02", "S03"), ("S03", "S01"))), "cycle"),
    # prototype used without validation in front of planning: S07 bypassed (S06 and S07 parallel)
    (WorkflowTemplate("x", "x", ("S06", "S07", "S08"), (("S06", "S08"), ("S07", "S08"))), "gate_bypassed"),
    # release without independent verification upstream
    (WorkflowTemplate("x", "x", ("S11", "S14", "S15"), (("S11", "S15"), ("S11", "S14"))), "gate_bypassed"),
    (WorkflowTemplate("x", "x", ("S01",), (), max_rework=-1), "bad_rework_limit"),
])
def test_invalid_workflows_are_rejected(tpl, code):
    with pytest.raises(WorkflowError) as e:
        workflow.validate(tpl)
    assert e.value.code == code


def test_cycle_error_names_members():
    t = WorkflowTemplate("x", "x", ("S01", "S02", "S03", "S04"),
                         (("S01", "S02"), ("S02", "S03"), ("S03", "S02"), ("S03", "S04")))
    with pytest.raises(WorkflowError) as e:
        workflow.validate(t)
    assert e.value.detail == ["S02", "S03", "S04"]       # nodes never reaching in-degree 0 (cycle + what depends on it)


def test_ready_stations_follow_dependencies_including_parallel_branches():
    full = workflow.template("full_product")
    assert workflow.ready_stations(full, []) == ["S01"]
    assert workflow.ready_stations(full, ["S01"], active=["S02"]) == []
    done = [f"S{i:02d}" for i in range(1, 12)]
    assert workflow.ready_stations(full, done) == ["S12", "S13"]            # testing and security in parallel
    assert workflow.ready_stations(full, done + ["S12"]) == ["S13"]          # S14 waits for both
    assert workflow.ready_stations(full, done + ["S12", "S13"]) == ["S14"]
    assert workflow.ready_stations(full, full.stations) == []


def test_rework_is_a_new_bounded_revision_redoing_descendants():
    full = workflow.template("full_product")
    rev, redo = workflow.plan_rework(full, "S12", 0)
    assert rev == 1 and redo == ["S12", "S14", "S15", "S16", "S17", "S18"]     # S13 is a sibling, not redone
    rev, redo = workflow.plan_rework(workflow.template("prototype_only"), "S06", 4)
    assert rev == 5 and redo == ["S06", "S07"]
    with pytest.raises(WorkflowError) as e:
        workflow.plan_rework(full, "S12", 3)
    assert e.value.code == "rework_limit_reached"
    with pytest.raises(WorkflowError) as e:
        workflow.plan_rework(workflow.template("prototype_only"), "S12", 0)
    assert e.value.code == "unknown_station"


# --- lifecycle ------------------------------------------------------------------------------------------------------
def test_product_lifecycle_transition_table():
    lifecycle.check_product_transition("draft", "active")
    lifecycle.check_product_transition("active", "on_hold")
    lifecycle.check_product_transition("on_hold", "active")
    for cur, tgt in (("draft", "retired"), ("cancelled", "active"), ("retired", "active"), ("active", "draft")):
        with pytest.raises(lifecycle.TransitionError):
            lifecycle.check_product_transition(cur, tgt)


def test_job_transitions_reasons_and_bounded_retries():
    t = lifecycle.check_job_transition("ready", "running", attempt=0, max_attempts=2)
    assert (t.status, t.attempt, t.is_retry) == ("running", 1, False)
    with pytest.raises(lifecycle.TransitionError) as e:
        lifecycle.check_job_transition("running", "failed", attempt=1, max_attempts=2)
    assert e.value.code == "reason_required"
    lifecycle.check_job_transition("running", "failed", attempt=1, max_attempts=2, reason="timeout after 300s")
    r = lifecycle.check_job_transition("failed", "ready", attempt=1, max_attempts=2)
    assert r.is_retry and r.attempt == 1
    assert lifecycle.check_job_transition("ready", "running", attempt=1, max_attempts=2).attempt == 2
    with pytest.raises(lifecycle.TransitionError) as e:            # second failure: no budget left
        lifecycle.check_job_transition("failed", "ready", attempt=2, max_attempts=2)
    assert e.value.code == "retry_limit_reached"
    for cur, tgt in (("completed", "running"), ("cancelled", "ready"), ("pending", "running"), ("running", "ready")):
        with pytest.raises(lifecycle.TransitionError) as e:
            lifecycle.check_job_transition(cur, tgt, attempt=0, max_attempts=3, reason="x")
        assert e.value.code == "invalid_job_transition"
    with pytest.raises(lifecycle.TransitionError):
        lifecycle.check_job_transition("running", "blocked", attempt=1, max_attempts=3, reason="   ")


def test_station_status_derivation_distinguishes_no_data_from_idle():
    J = lifecycle.JobView
    m = lifecycle.station_metrics
    assert m(None).status == "NO_DATA" and m(None).failure_rate is None
    assert m([]).status == "IDLE" and m([]).failure_rate is None
    assert m([J("completed")]).status == "IDLE" and m([J("completed")]).failure_rate == 0.0
    assert m([J("ready"), J("completed")]).status == "READY"
    assert m([J("running"), J("blocked")]).status == "RUNNING"
    assert m([J("blocked"), J("waiting")]).status == "BLOCKED"
    assert m([J("waiting")]).status == "WAITING"
    assert m([J("failed")]).status == "FAILED"
    assert m([J("running")], maintenance=True).status == "MAINTENANCE"
    # degraded: running with a failure rate >= 50 % over >= 4 finished outcomes
    jobs = [J("running"), J("failed"), J("failed"), J("completed"), J("completed", attempt_failures=0)]
    met = m(jobs)
    assert met.status == "DEGRADED" and met.failures == 2 and met.completed == 2 and met.failure_rate == 0.5
    assert m([J("running"), J("failed"), J("completed")]).status == "RUNNING"        # too few outcomes to judge
    assert m([J("completed", attempt_failures=2), J("ready")]).failures == 2


# --- traceability ---------------------------------------------------------------------------------------------------
def test_trace_links_orphans_and_coverage():
    trace.check_link("requirement", "realized_by", "prototype", "REQ-1", "7")
    for args, code in ((("requirement", "built_into", "build", "1", "2"), "link_not_allowed"),
                       (("release", "realized_by", "requirement", "1", "2"), "link_not_allowed"),
                       (("alien", "derives", "requirement", "1", "2"), "unknown_node_type"),
                       (("requirement", "derives", "requirement", "1", "1"), "self_link")):
        with pytest.raises(trace.TraceError) as e:
            trace.check_link(*args)
        assert e.value.code == code
    N, L = trace.Node, trace.Link
    r1, r2, p, t, b = N("requirement", "1"), N("requirement", "2"), N("prototype", "9"), N("task", "4"), N("build", "5")
    links = [L(r1, "realized_by", p), L(p, "realized_by", t), L(r1, "verified_by", N("test_record", "3"))]
    assert trace.orphans([r1, r2, p, t, b], links) == [b]           # requirements are roots; the build has no context
    cov = trace.requirement_coverage(["1", "2"], links)
    assert cov == {"total": 2, "realized": ["1"], "verified": ["1"], "unrealized": ["2"], "unverified": ["2"]}
    assert set(trace.RELATIONS) >= {"realized_by", "verified_by", "approves", "deployed_as"}


def test_kernel_factory_never_imports_backend():
    import ast
    from pathlib import Path
    root = Path(stations.__file__).parent
    for path in root.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                assert not any(n == "app" or n.startswith("app.") or n.startswith("backend") for n in names), path
    assert datetime.now(timezone.utc)      # module import sanity
