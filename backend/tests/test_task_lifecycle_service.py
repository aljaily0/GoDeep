"""Task journey service (app/task_lifecycle.py): transition table, derived status, guard, events, rollback.

Every test runs on in-memory SQLite and, when TEST_DATABASE_URL is set, on a real PostgreSQL schema (conftest pg_engine).
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import task_lifecycle as tl
from app.db import Base
from app.kernel_stores import metadata as kernel_metadata
from app.models import Company, EnterpriseAuditEvent, Membership, OutboxEvent, Task, TaskEvent, User
from app.problem import ProblemError
from app.security import hash_password


@pytest.fixture(params=["sqlite", "postgres"])
def Session(request):
    if request.param == "postgres":
        engine = request.getfixturevalue("pg_engine")
    else:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        kernel_metadata.create_all(engine)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    if request.param == "sqlite":
        engine.dispose()


@pytest.fixture
def world(Session):
    db = Session()
    a, b = Company(name="A"), Company(name="B")
    u = User(email="o@t.local", full_name="o", password_hash=hash_password("x" * 14))
    v = User(email="m@t.local", full_name="m", password_hash=hash_password("x" * 14))
    db.add_all([a, b, u, v]); db.flush()
    db.add_all([Membership(user_id=u.id, company_id=a.id, role="owner"), Membership(user_id=v.id, company_id=a.id, role="admin")])
    db.commit()
    yield SimpleNamespace(Session=Session, db=db, a=a.id, b=b.id, u=u.id, v=v.id)
    db.rollback(); db.close()      # release locks: the next PostgreSQL test truncates every table


def new_task(w, org=None, creator=None, title="t", commit=True):
    t = Task(company_id=org or w.a, title=title, created_by=creator or w.u)
    w.db.add(t); w.db.flush()
    tl.record_created(w.db, t, actor_user_id=creator or w.u, source="test")
    if commit:
        w.db.commit()
    return t


def force_state(db, task, state, commit=True):
    """Test-only: put a task in any state with a core UPDATE (the guard only watches ORM attribute writes)."""
    db.execute(update(Task).where(Task.id == task.id).values(journey_state=state, status=tl.STATUS_FOR[state]))
    if commit:
        db.commit()
    db.refresh(task)


def go(w, task, to, op="started", reason="", **kw):
    ev = tl.transition(w.db, task, to, actor_user_id=w.u, operation=op, reason=reason, **kw)
    w.db.commit()
    return ev


# --- the table -----------------------------------------------------------------------------------------------------
def test_table_is_total_and_statuses_are_the_five_legacy_values():
    assert set(tl.TRANSITIONS) == set(tl.STATES) == set(tl.STATUS_FOR)
    assert set(tl.STATUS_FOR.values()) == {"pending", "approved", "rejected", "in_progress", "completed"}
    assert tl.TRANSITIONS[tl.COMPLETED] == frozenset()
    for s in tl.REOPENABLE:
        assert tl.TRANSITIONS[s] == frozenset() and tl.CREATED in tl.allowed_targets(s, include_reopen=True)


@pytest.mark.parametrize("src", tl.STATES)
def test_every_allowed_and_forbidden_transition(world, src):
    w = world                      # no commits (PostgreSQL commits are slow): a refused transition writes nothing
    for dst in tl.STATES:
        task = new_task(w, title=f"{src}->{dst}", commit=False)
        force_state(w.db, task, src, commit=False)
        if dst in tl.TRANSITIONS[src]:
            ev = tl.transition(w.db, task, dst, actor_user_id=w.u, operation="started")
            assert (task.journey_state, task.status) == (dst, tl.STATUS_FOR[dst])
            assert (ev.from_state, ev.to_state, ev.to_status) == (src, dst, tl.STATUS_FOR[dst])
            w.db.refresh(task)
            assert (task.journey_state, task.status) == (dst, tl.STATUS_FOR[dst])        # persisted
        else:
            with pytest.raises(ProblemError) as exc:
                tl.transition(w.db, task, dst, actor_user_id=w.u, operation="started")
            expected = "task_reopen_required" if (src in tl.REOPENABLE and dst == tl.CREATED) else "invalid_task_transition"
            assert exc.value.status_code == 409 and exc.value.code == expected, (src, dst)
            w.db.refresh(task)
            assert task.journey_state == src
    w.db.rollback()


def test_database_check_pins_status_to_journey(world):
    w = world
    task = new_task(w)
    with pytest.raises(IntegrityError):
        w.db.execute(update(Task).where(Task.id == task.id).values(journey_state="REJECTED"))   # status stays pending
        w.db.commit()
    w.db.rollback()
    with pytest.raises(IntegrityError):
        w.db.execute(update(Task).where(Task.id == task.id).values(journey_state="BOGUS"))
        w.db.commit()
    w.db.rollback()


# --- rejected / reopen ---------------------------------------------------------------------------------------------
def test_rejected_task_cannot_silently_return_to_pending(world):
    w = world
    task = new_task(w)
    go(w, task, tl.REJECTED, "rejected", reason="no")
    assert task.status == "rejected"
    task.status = "pending"                                    # the legacy "edit resets to pending" behaviour
    with pytest.raises(RuntimeError, match="outside task_lifecycle"):
        w.db.flush()
    w.db.rollback(); w.db.refresh(task)
    assert (task.status, task.journey_state) == ("rejected", tl.REJECTED)
    with pytest.raises(ProblemError) as exc:
        tl.transition(w.db, task, tl.CREATED, actor_user_id=w.u, operation="reopened", reason="x")
    assert exc.value.code == "task_reopen_required"
    w.db.rollback()


def test_reopen_is_explicit_and_requires_a_reason(world):
    w = world
    for closed in sorted(tl.REOPENABLE):
        task = new_task(w, title=closed)
        force_state(w.db, task, closed)
        with pytest.raises(ProblemError) as exc:
            tl.reopen(w.db, task, actor_user_id=w.u, reason="  ")
        assert (exc.value.status_code, exc.value.code) == (422, "reason_required")
        w.db.rollback()
        ev = tl.reopen(w.db, task, actor_user_id=w.u, reason="new facts"); w.db.commit()
        assert (task.journey_state, task.status) == (tl.CREATED, "pending")
        assert (ev.operation, ev.from_state, ev.to_state, ev.reason) == ("reopened", closed, tl.CREATED, "new facts")
    live = new_task(w, title="live")
    with pytest.raises(ProblemError) as exc:
        tl.reopen(w.db, live, actor_user_id=w.u, reason="x")
    assert exc.value.code == "invalid_task_transition"
    w.db.rollback()
    done = new_task(w, title="done"); force_state(w.db, done, tl.COMPLETED)
    with pytest.raises(ProblemError):
        tl.reopen(w.db, done, actor_user_id=w.u, reason="x")
    w.db.rollback()


# --- guard ---------------------------------------------------------------------------------------------------------
def test_guard_rejects_direct_status_and_journey_writes(world):
    w = world
    task = new_task(w)
    task.status = "approved"
    with pytest.raises(RuntimeError, match="task state changed outside task_lifecycle"):
        w.db.flush()
    w.db.rollback(); w.db.refresh(task)
    task.journey_state = "APPROVED"
    with pytest.raises(RuntimeError, match="outside task_lifecycle"):
        w.db.flush()
    w.db.rollback()
    w.db.add(Task(company_id=w.a, title="x", created_by=w.u, status="approved"))
    with pytest.raises(RuntimeError, match="outside task_lifecycle"):
        w.db.flush()
    w.db.rollback()
    w.db.add(Task(company_id=w.a, title="x", created_by=w.u, journey_state="EXECUTING"))
    with pytest.raises(RuntimeError, match="outside task_lifecycle"):
        w.db.flush()
    w.db.rollback()


def test_guard_allows_new_default_tasks_content_edits_and_same_value_writes(world):
    w = world
    task = new_task(w)
    assert (task.status, task.journey_state) == ("pending", "CREATED")
    task.title, task.status = "renamed", "pending"             # same value is not a state change
    w.db.flush(); w.db.commit()
    w.db.add(Task(company_id=w.a, title="explicit", created_by=w.u, status="pending", journey_state="CREATED"))
    w.db.commit()


def test_guard_switch_can_be_turned_off(world, monkeypatch):
    w = world
    task = new_task(w)
    monkeypatch.setattr(tl, "GUARD_ENFORCED", False)
    task.status = "approved"
    with pytest.raises(IntegrityError):                       # no RuntimeError: only the DB CHECK still protects
        w.db.flush()
    w.db.rollback()


# --- events, audit, outbox -----------------------------------------------------------------------------------------
def test_event_sequence_audit_and_outbox_are_written_together(world):
    w = world
    task = new_task(w)
    go(w, task, tl.AWAITING_APPROVAL, "plan_ready")
    go(w, task, tl.APPROVED, "approved", reason="ok", details={"via": "test"})
    go(w, task, tl.EXECUTING, "started")
    events = tl.list_events(w.db, w.a, task.id)
    assert [e.seq for e in events] == [1, 2, 3, 4]
    assert [e.to_state for e in events] == ["CREATED", "AWAITING_APPROVAL", "APPROVED", "EXECUTING"]
    assert events[0].from_state is None and events[0].operation == "created" and '"source": "test"' in events[0].details
    assert [e.to_status for e in events] == ["pending", "pending", "approved", "in_progress"]
    assert events[2].reason == "ok" and events[2].actor_user_id == w.u and events[2].actor_kind == "user"
    actions = {r[0] for r in w.db.execute(select(EnterpriseAuditEvent.action).where(EnterpriseAuditEvent.organization_id == w.a))}
    assert {"task.plan_ready", "task.approved", "task.started"} <= actions
    types = {r[0] for r in w.db.execute(select(OutboxEvent.event_type).where(OutboxEvent.organization_id == w.a))}
    assert {"aurora.task.approved.v1", "aurora.task.started.v1"} <= types
    custom = tl.transition(w.db, task, tl.COMPLETED, actor_user_id=None, actor_kind="agent", operation="completed",
                           audit_action="task.completed_by_agent"); w.db.commit()
    assert custom.actor_kind == "agent" and custom.actor_user_id is None


def test_record_created_is_idempotent_and_duplicate_events_are_rejected(world):
    w = world
    task = new_task(w)
    again = tl.record_created(w.db, task, actor_user_id=w.u); w.db.commit()
    assert again.seq == 1 and w.db.execute(select(func.count()).select_from(TaskEvent)).scalar() == 1
    w.db.add(TaskEvent(organization_id=w.a, task_id=task.id, seq=1, event_type="x", operation="x", to_state="CREATED",
                       to_status="pending"))
    with pytest.raises(IntegrityError):
        w.db.flush()
    w.db.rollback()
    done = new_task(w); force_state(w.db, done, tl.COMPLETED)
    with pytest.raises(ValueError):
        tl.record_created(w.db, done, actor_user_id=w.u)


def test_duplicate_transition_is_a_conflict_not_a_second_event(world):
    w = world
    task = new_task(w)
    go(w, task, tl.APPROVED, "approved")
    with pytest.raises(ProblemError) as exc:
        tl.transition(w.db, task, tl.APPROVED, actor_user_id=w.u, operation="approved")
    assert exc.value.code == "invalid_task_transition"
    w.db.rollback()
    assert len(tl.list_events(w.db, w.a, task.id)) == 2


def test_stale_state_is_a_conflict(world):
    w = world
    task = new_task(w)
    other = w.Session()
    t2 = tl.load_task_for_update(other, w.a, task.id)
    tl.transition(other, t2, tl.REJECTED, actor_user_id=w.u, operation="rejected", reason="r"); other.commit(); other.close()
    with pytest.raises(ProblemError) as exc:                  # `task` still believes it is CREATED
        tl.transition(w.db, task, tl.APPROVED, actor_user_id=w.u, operation="approved")
    assert exc.value.code == "task_state_conflict"
    w.db.rollback()


def test_rollback_leaves_no_partial_event_audit_outbox_or_state(world, monkeypatch):
    w = world
    task = new_task(w)
    before = [w.db.execute(select(func.count()).select_from(m)).scalar() for m in (TaskEvent, EnterpriseAuditEvent, OutboxEvent)]

    def boom(*a, **k):
        raise RuntimeError("outbox down")
    monkeypatch.setattr(tl, "enqueue_outbox_event", boom)
    with pytest.raises(RuntimeError, match="outbox down"):
        tl.transition(w.db, task, tl.APPROVED, actor_user_id=w.u, operation="approved")
    w.db.rollback()
    monkeypatch.undo()
    after = [w.db.execute(select(func.count()).select_from(m)).scalar() for m in (TaskEvent, EnterpriseAuditEvent, OutboxEvent)]
    assert after == before
    w.db.refresh(task)
    assert (task.journey_state, task.status) == (tl.CREATED, "pending")
    go(w, task, tl.APPROVED, "approved")                      # and the task is still usable afterwards
    assert [e.seq for e in tl.list_events(w.db, w.a, task.id)] == [1, 2]


# --- governance helpers --------------------------------------------------------------------------------------------
def test_can_review_self_review_rule(world):
    w = world
    t_by_owner = new_task(w, creator=w.u)
    owner_ctx = SimpleNamespace(user=SimpleNamespace(id=w.u), role="owner")
    admin_ctx = SimpleNamespace(user=SimpleNamespace(id=w.v), role="admin")
    assert tl.can_review(w.db, admin_ctx, t_by_owner) is True               # someone else's task
    assert tl.can_review(w.db, owner_ctx, t_by_owner) is False              # own task, two members
    t_by_admin = new_task(w, creator=w.v)
    assert tl.can_review(w.db, admin_ctx, t_by_admin) is False              # an admin never self-reviews
    solo = Company(name="Solo"); w.db.add(solo); w.db.flush()
    w.db.add(Membership(user_id=w.u, company_id=solo.id, role="owner")); w.db.commit()
    own = new_task(w, org=solo.id, creator=w.u)
    assert tl.can_review(w.db, owner_ctx, own) is True                      # sole owner may


def test_load_task_for_update_is_tenant_scoped(world):
    w = world
    task = new_task(w)
    assert tl.load_task_for_update(w.db, w.a, task.id).id == task.id
    assert tl.load_task_for_update(w.db, w.b, task.id) is None
    w.db.rollback()


def test_plans_are_versioned_and_latest_wins(world):
    w = world
    task = new_task(w)
    assert tl.latest_plan(w.db, task) is None
    p1 = tl.save_plan(w.db, task, [{"title": "a"}, {"title": "b", "depends_on": [1]}], "test", created_by=w.u)
    p2 = tl.save_plan(w.db, task, [{"title": "c"}], "test", summary="v2"); w.db.commit()
    assert (p1.version, p2.version) == (1, 2) and p1.content_digest != p2.content_digest
    plan, steps = tl.latest_plan(w.db, task)
    assert plan.version == 2 and [s.title for s in steps] == ["c"]
    with pytest.raises(ValueError):
        tl.save_plan(w.db, task, [], "test")
