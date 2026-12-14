#!/usr/bin/env python3
"""Run AURORA's independent verification pipeline against an artifact directory."""
from __future__ import annotations
import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from aurora.tvcp import AuditLog, TVCPVerifier, parse_signature_command  # noqa: E402
from aurora.verification import DeploymentGate  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", nargs="?", default=".", help="artifact directory to verify")
    parser.add_argument("--audit-log", default=".aurora/tvcp-audit.jsonl")
    args = parser.parse_args()
    verifier = TVCPVerifier(
        args.artifact,
        signature_command=parse_signature_command(os.getenv("AURORA_SIGNATURE_VERIFY_COMMAND")),
        audit_log=AuditLog(args.audit_log),
    )
    evidence = verifier.verify_artifact()
    decision = DeploymentGate().evaluate(evidence.artifact_digest, evidence)
    print(json.dumps({
        "evidence": evidence.model_dump(mode="json"),
        "promotion": decision.model_dump(mode="json"),
    }, indent=2))
    return 0 if decision.allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())
