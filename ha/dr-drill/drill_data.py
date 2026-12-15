"""Seed / snapshot / compare helper for ha/dr-drill/restore_drill.sh.

Reads DATABASE_URL from the environment and imports the backend modules READ-ONLY (PYTHONPATH=backend); it never
writes to the repository. It must only ever be pointed at a THROWAWAY database.

  seed      create organizations, tasks, a real hash-chained audit log (backend append_audit_event) and outbox rows
  snapshot  exact row counts + content md5 per table, sequence positions, and verify_audit_chain per organization
  compare   diff two snapshots (counts, md5, sequences, chains) -> exit 1 on any difference or invalid chain
  tamper    prove the chain verifier has teeth on this database: mutate a row inside a rolled-back transaction
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time



def _load() -> None:
    """Import the backend lazily so `compare` works without a database or PYTHONPATH."""
    global text, SessionLocal, engine, append_audit_event, enqueue_outbox_event, verify_audit_chain, Company, Task, User
    if not os.environ.get("DATABASE_URL"):
        sys.exit("DATABASE_URL is required (throwaway database only)")
    from sqlalchemy import text
    from app.db import SessionLocal, engine
    from app.enterprise_core import append_audit_event, enqueue_outbox_event, verify_audit_chain
    from app.models import Company, Task, User


def seed(orgs: int, events: int, tasks: int) -> None:
    started = time.perf_counter()
    db = SessionLocal()
    try:
        user = User(email="drill@example.invalid", full_name="Drill User", password_hash="x" * 60)
        db.add(user)
        db.flush()
        org_ids = []
        for i in range(orgs):
            c = Company(name=f"Drill Org {i + 1}")
            db.add(c)
            db.flush()
            org_ids.append(c.id)
        db.commit()
        for org in org_ids:
            for t in range(tasks):
                db.add(Task(company_id=org, title=f"drill task {t}", created_by=user.id))
            db.commit()
            for n in range(events):
                append_audit_event(db, org, user.id, "drill.event", "drill", n, {"n": n, "org": org})
                if n % 4 == 0:
                    enqueue_outbox_event(db, org, "aurora.drill.event.v1", "drill", n, {"n": n})
                if n % 200 == 199:
                    db.commit()
            db.commit()
        # one dead-lettered and one published outbox row so their state must survive the restore too
        db.execute(text("UPDATE outbox_events SET published_at = now() WHERE id = "
                        "(SELECT id FROM outbox_events ORDER BY created_at LIMIT 1)"))
        db.execute(text("UPDATE outbox_events SET dead_lettered_at = now(), attempts = 5, last_error = 'DrillPoison' "
                        "WHERE id = (SELECT id FROM outbox_events WHERE published_at IS NULL ORDER BY created_at DESC LIMIT 1)"))
        db.commit()
    finally:
        db.close()
    print(json.dumps({"seeded_orgs": orgs, "audit_events_per_org": events, "tasks_per_org": tasks,
                      "seconds": round(time.perf_counter() - started, 2)}))


def snapshot(out: str) -> None:
    snap: dict = {"tables": {}, "sequences": {}, "audit_chains": {}}
    with engine.connect() as conn:
        tables = [r[0] for r in conn.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"))]
        for t in tables:
            q = f'"{t}"'
            count = conn.execute(text(f"SELECT count(*) FROM {q}")).scalar()
            digest = conn.execute(text(
                f"SELECT coalesce(md5(string_agg(x::text, '|' ORDER BY x::text)), '') FROM {q} x")).scalar()
            snap["tables"][t] = {"rows": count, "md5": digest}
        for name, last in conn.execute(text(
                "SELECT sequencename, last_value FROM pg_sequences WHERE schemaname = 'public' ORDER BY 1")):
            snap["sequences"][name] = last
    db = SessionLocal()
    try:
        for (org_id,) in db.execute(text("SELECT id FROM companies ORDER BY id")):
            snap["audit_chains"][str(org_id)] = verify_audit_chain(db, org_id)
    finally:
        db.close()
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, indent=2, sort_keys=True)
    total = sum(v["rows"] for v in snap["tables"].values())
    print(json.dumps({"tables": len(snap["tables"]), "total_rows": total,
                      "audit_chains": {k: v["valid"] for k, v in snap["audit_chains"].items()}}))


def compare(a_path: str, b_path: str) -> int:
    a, b = (json.load(open(p, encoding="utf-8")) for p in (a_path, b_path))
    problems = []
    for t in sorted(set(a["tables"]) | set(b["tables"])):
        if a["tables"].get(t) != b["tables"].get(t):
            problems.append(f"table {t}: source={a['tables'].get(t)} restored={b['tables'].get(t)}")
    for s in sorted(set(a["sequences"]) | set(b["sequences"])):
        if a["sequences"].get(s) != b["sequences"].get(s):
            problems.append(f"sequence {s}: source={a['sequences'].get(s)} restored={b['sequences'].get(s)}")
    if a["audit_chains"] != b["audit_chains"]:
        problems.append(f"audit chain result differs: source={a['audit_chains']} restored={b['audit_chains']}")
    for org, res in b["audit_chains"].items():
        if not res["valid"]:
            problems.append(f"restored audit chain INVALID for org {org}: {res}")
    if not b["audit_chains"]:
        problems.append("no organizations in restored database: nothing verified")
    if problems:
        print("COMPARE FAILED")
        print("\n".join(problems))
        return 1
    print("COMPARE OK: row counts, content md5, sequences and audit chains identical")
    return 0


def tamper() -> int:
    """1) a plain UPDATE must be refused by the restored append-only trigger (proves the trigger survived the restore);
    2) with triggers disabled for ONE rolled-back transaction (superuser session_replication_role=replica, i.e. what an
       attacker with a privileged role could do) the backend chain verifier must report the chain invalid."""
    from sqlalchemy.exc import DBAPIError
    sql = ("UPDATE enterprise_audit_events SET details = '{\"tampered\"\\:true}' WHERE id = "
           "(SELECT id FROM enterprise_audit_events WHERE organization_id = :o ORDER BY seq OFFSET 5 LIMIT 1)")
    db = SessionLocal()
    try:
        org = db.execute(text("SELECT organization_id FROM enterprise_audit_events ORDER BY organization_id LIMIT 1")).scalar()
        before = verify_audit_chain(db, org)
        db.rollback()
        trigger_blocked = None
        try:
            db.execute(text(sql), {"o": org})
            trigger_blocked = False
        except DBAPIError as exc:
            trigger_blocked = "append-only" in str(exc)
        db.rollback()
        db.execute(text("SET LOCAL session_replication_role = replica"))
        db.execute(text(sql), {"o": org})
        after = verify_audit_chain(db, org)
        db.rollback()
        final = verify_audit_chain(db, org)
        result = {"organization": org, "before": before, "update_blocked_by_append_only_trigger": trigger_blocked,
                  "after_trigger_bypassed_tamper": after, "after_rollback": final}
        print(json.dumps(result))
        ok = before["valid"] and trigger_blocked and (not after["valid"]) and final["valid"]
        return 0 if ok else 1
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed"); s.add_argument("--orgs", type=int, default=3)
    s.add_argument("--events", type=int, default=2000); s.add_argument("--tasks", type=int, default=200)
    sn = sub.add_parser("snapshot"); sn.add_argument("out")
    c = sub.add_parser("compare"); c.add_argument("a"); c.add_argument("b")
    sub.add_parser("tamper")
    args = p.parse_args()
    if args.cmd != "compare":
        _load()
    if args.cmd == "seed":
        seed(args.orgs, args.events, args.tasks)
    elif args.cmd == "snapshot":
        snapshot(args.out)
    elif args.cmd == "compare":
        sys.exit(compare(args.a, args.b))
    else:
        sys.exit(tamper())
