#!/usr/bin/env python3
"""AURORA Incremental Verification & Test Evidence Engine - CLI.

  plan   [scope] [--json]     dry run: classify units, show what would run (executes nothing)
  run    [scope] [--only ID]  plan, execute ONLY selected units, record evidence
  status [--profile P]        re-validate stored evidence (no execution)
  baseline set <ref> | show   record the mission baseline used when no scope flag is given
  export <file> | import <file> [--origin NAME] | forget <test_id>

scope: --worktree (default) | --staged | --base REF ; --all-known ; --profile P (repeatable) ; --scope PATHPREFIX
Exit codes: 0 ok, 1 selected/failed tests (run) or error, 2 usage/config error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evidence import changes as ch  # noqa: E402
from evidence import manifest as mf  # noqa: E402
from evidence import planner, runner, transfer  # noqa: E402
from evidence.store import open_store  # noqa: E402
from evidence.validator import Context, evaluate  # noqa: E402


def build_parser():
    p = argparse.ArgumentParser(prog="aurora_tests.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", default=str(Path(__file__).resolve().parents[2]), help="repository root")
    p.add_argument("--rebuild-store", action="store_true", help="rename a corrupt store aside and start a new one")
    p.add_argument("--no-cache", action="store_true", help="bypass the (path,size,mtime) hash cache")
    sub = p.add_subparsers(dest="cmd", required=True)

    def scope(sp):
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--worktree", action="store_true")
        g.add_argument("--staged", action="store_true")
        g.add_argument("--base", metavar="REF")
        sp.add_argument("--all-known", action="store_true")
        sp.add_argument("--profile", action="append")
        sp.add_argument("--scope", action="append", metavar="PATHPREFIX")
        sp.add_argument("--only", action="append", metavar="TEST_ID")
        sp.add_argument("--json", action="store_true")
        sp.add_argument("--verbose", action="store_true")
    scope(sub.add_parser("plan"))
    r = sub.add_parser("run"); scope(r); r.add_argument("--timeout", type=int)
    s = sub.add_parser("status"); s.add_argument("--profile", action="append"); s.add_argument("--json", action="store_true"); s.add_argument("--verbose", action="store_true")
    b = sub.add_parser("baseline"); b.add_argument("action", choices=["set", "show"]); b.add_argument("ref", nargs="?")
    sub.add_parser("export").add_argument("file")
    i = sub.add_parser("import"); i.add_argument("file"); i.add_argument("--origin", default="bundle")
    sub.add_parser("forget").add_argument("test_id")
    return p


def _changes(root, a, store):
    if getattr(a, "staged", False):
        return ch.changed_files(root, "staged"), "staged"
    if getattr(a, "base", None):
        return ch.changed_files(root, "base", a.base), f"base {a.base}"
    if getattr(a, "worktree", False):
        return ch.changed_files(root, "worktree"), "worktree"
    bl = store.get_meta("baseline")
    if bl:
        return ch.changed_files(root, "base", bl), f"baseline {bl[:12]}"
    return ch.changed_files(root, "worktree"), "worktree"


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    root = Path(a.root).resolve()
    try:
        manifest = mf.load(root)
        store = open_store(root, rebuild=a.rebuild_store)
        ctx = Context(root, manifest, store, use_cache=not a.no_cache and a.cmd != "run")  # `run` always re-hashes
        return _dispatch(a, root, manifest, store, ctx)
    except (mf.ManifestError, ch.GitError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        try:
            store.close()
        except NameError:
            pass


def _dispatch(a, root, manifest, store, ctx) -> int:
    if a.cmd in ("plan", "run"):
        if a.cmd == "run" and store.corrupt:
            print("error: evidence store is corrupt; re-run with --rebuild-store", file=sys.stderr)
            return 2
        changes, label = _changes(root, a, store)
        units = mf.discover(root, manifest, a.profile)
        only = set(a.only) if a.only else None
        if only and not only <= {u["id"] for u in units}:
            print("error: unknown --only test id(s): " + ", ".join(sorted(only - {u["id"] for u in units})), file=sys.stderr)
            return 2
        pl = planner.plan(ctx, store, units, changes, a.all_known, only, a.scope)
        pl["change_source"] = label
        result = None
        if a.cmd == "run":
            result = runner.run_plan(ctx, store, pl, a.timeout, log=lambda m: print(m, file=sys.stderr))
        if a.json:
            print(json.dumps({"plan": pl, "run": result and {k: v for k, v in result.items() if k != "records"}}, indent=1, sort_keys=True))
        else:
            print(f"Change source: {label}")
            print(planner.format_human(pl, a.verbose))
            if result:
                print(f"Executed {len(result['executed'])} unit(s) [run {result['run_id']}]")
                for e in result["executed"]:
                    print(f"  {e['result']:<11} {e['id']} {e['failure_class']}".rstrip())
        if result:
            return 0 if all(e["result"] == "PASSED" for e in result["executed"]) else 1
        return 0
    if a.cmd == "status":
        rows = []
        for u in mf.discover(root, manifest, a.profile):
            ev = evaluate(ctx, u, store.records_for(u["id"])) if not store.corrupt else {"state": "UNKNOWN", "reasons": [{"kind": "store-corrupt", "detail": "store corrupt"}]}
            rows.append({"id": u["id"], "state": ev["state"] or "NONE", "reasons": [r["detail"] for r in ev["reasons"]]})
        counts: dict = {}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
        if a.json:
            print(json.dumps({"counts": counts, "units": rows}, indent=1, sort_keys=True))
        else:
            print(f"Hash cache: {'IN USE (`run` always re-hashes)' if ctx.use_cache else 'bypassed'}")
            print("Evidence states: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
            for r in rows:
                if a.verbose or r["state"] not in ("VALID", "NONE"):
                    print(f"  {r['state']:<11} {r['id']}  {'; '.join(r['reasons'])[:200]}")
        return 0
    if a.cmd == "baseline":
        if a.action == "set":
            if not a.ref:
                print("error: baseline set needs a ref", file=sys.stderr)
                return 2
            store.set_meta("baseline", ch.resolve_ref(root, a.ref))
        print("baseline:", store.get_meta("baseline") or "(none)")
        return 0
    if a.cmd == "export":
        print(json.dumps(transfer.export_bundle(ctx, store, mf.discover(root, manifest), a.file)))
        return 0
    if a.cmd == "import":
        res = transfer.import_bundle(ctx, store, a.file, a.origin)
        print(json.dumps(res, indent=1))
        return 1 if res["rejected"] else 0
    if a.cmd == "forget":
        print(f"superseded {store.supersede(a.test_id)} record(s) for {a.test_id} (retained, no longer used)")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
