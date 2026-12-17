"""Seal existing audit chain heads with the keyed head MAC (V6-01 / V6-02 upgrade step).

Usage (owner or app role; AUDIT_HMAC_KEY must be set):   python -m app.audit_seal [--org ID]

For each organization: verify the chain with sealing NOT required; refuse to seal a chain that does not verify; then
write head_key_id/head_mac/keyed_since_seq. keyed_since_seq = seq of the first keyed event, or (legacy-only chain)
head.seq + 1, i.e. every FUTURE event must be keyed. Idempotent: sealed heads are skipped. Run it right after enabling
the key, before turning on strict verification; do NOT automate it on a schedule (it would bless a chain forged
before the run). It also backfills the signed key-rotation boundaries (V6-13) of a verified chain, sealed or not.
"""
from __future__ import annotations

import argparse
import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit_keys import get_keyring
from app.enterprise_core import _load_head, record_key_boundary, seal_head, set_rls_org, verify_audit_chain
from app.models import Company


def seal_org(db: Session, organization_id: int) -> dict:
    current = get_keyring().current()
    if current is None:
        return {"organization_id": organization_id, "sealed": False, "reason": "no_key_configured"}
    set_rls_org(db, organization_id)
    db.execute(select(Company.id).where(Company.id == organization_id).with_for_update(key_share=True))
    head = _load_head(db, organization_id)
    if head is None:
        db.rollback()
        return {"organization_id": organization_id, "sealed": False, "reason": "no_events"}
    res = verify_audit_chain(db, organization_id, require_sealed=False, require_boundaries=False)
    if not res["valid"]:
        db.rollback()
        return {"organization_id": organization_id, "sealed": False, "reason": res.get("reason") or "chain_invalid",
                "first_invalid_seq": res.get("first_invalid_seq")}
    ring = get_keyring()
    written = 0
    seen: set = set()
    for seg in res["segments"]:     # first row of every key id in the verified chain (segments are in seq order)
        if seg["alg"] != "sha256" and seg["key_id"] not in seen:
            seen.add(seg["key_id"])
            written += record_key_boundary(db, organization_id, seg["key_id"], ring.get(seg["key_id"]), seg["from_seq"])
    extra = {"boundaries_written": written} if written else {}
    if res["sealed"]:
        db.commit()
        return {"organization_id": organization_id, "sealed": True, "reason": "already_sealed", **extra}
    keyed = [s["from_seq"] for s in res["segments"] if s["alg"] != "sha256"]
    seal_head(head, current[0], current[1], min(keyed) if keyed else head.seq + 1)
    db.commit()
    return {"organization_id": organization_id, "sealed": True, "keyed_since_seq": head.keyed_since_seq, **extra}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--org", type=int, default=None)
    args = ap.parse_args(argv)
    from app.db import SessionLocal
    with SessionLocal() as lister:
        org_ids = [args.org] if args.org else [r[0] for r in lister.execute(select(Company.id).order_by(Company.id))]
    failed = 0
    for org in org_ids:
        with SessionLocal() as db:
            out = seal_org(db, org)
        print(out)
        failed += 0 if out["sealed"] or out["reason"] == "no_events" else 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
