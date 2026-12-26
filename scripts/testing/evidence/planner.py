"""Test selection.  Every known unit gets a classification and a machine + human explanation.

Classes: REUSED (valid evidence), AFFECTED (evidence exists but is not VALID), NEW (never recorded),
REQUIRED_REGRESSION (security scope triggered), BLOCKED (profile cannot run here), plus ``selected``
(will execute) which additionally depends on scope:

* default scope = units whose dependency closure intersects the change set, new/changed test files,
  units with uncertain dependency analysis in an affected area, and security-scope-tagged tests whose
  scope files changed.  ``--all-known`` widens scope to every discovered unit.
* validity is content based and never depends on the change set; the change set only decides *scope*
  and enriches explanations.  A unit out of scope with stale/no evidence is reported (not hidden) and
  is never reported as REUSED.
* a triggered security scope forces REQUIRED_REGRESSION only if the evidence is not VALID, or the
  scope sets ``always_rerun_on_change = true``.  (Scope files are also added to tagged tests'
  dependency sets, so a real content change already invalidates their evidence.)
"""
from __future__ import annotations

from . import manifest as mf
from .changes import touched_paths
from .fingerprint import glob_match
from .validator import evaluate

RUNNABLE = ("NEW", "AFFECTED", "REQUIRED_REGRESSION")


def _triggered_scopes(manifest, path, touched):
    out = []
    for s in manifest["security_scopes"]:
        if glob_match(path, s.get("tests", [])) and any(glob_match(t, s.get("globs", [])) for t in touched):
            out.append(s)
    return out


def plan(ctx, store, units, changes, all_known=False, only=None, scope_paths=None) -> dict:
    touched = touched_paths(changes)
    renamed = {c["path"]: c["old"] for c in changes if c["status"] == "R"}
    out, warnings = [], []
    if getattr(store, "corrupt", False):
        warnings.append(f"evidence store is corrupt ({store.reason}); all units are UNKNOWN. Use --rebuild-store to start a new store.")
    for u in units:
        pr = ctx.profile(u["profile"])
        fp = ctx.fingerprint(u)
        if getattr(store, "corrupt", False):
            ev = {"state": "UNKNOWN", "reasons": [{"kind": "store-corrupt", "detail": "evidence store is corrupt"}], "record": None}
        else:
            ev = evaluate(ctx, u, store.records_for(u["id"]))
        closure = {u["path"], *fp["deps"], *fp["config_files"]}
        old = (ev["record"] or {}).get("deps")  # recorded deps too, so deleted/renamed dependencies still select the unit
        if isinstance(old, dict):
            closure |= set(old)
        hit = sorted(closure & touched)
        scopes = _triggered_scopes(ctx.manifest, u["path"], touched)
        uncertain = bool(fp["deps_uncertain"] or fp["unavailable"])
        roots = pr["python_roots"] or ["frontend"]
        uncertain_hit = uncertain and any(t.split("/")[0] in {r.split("/")[0] for r in roots} for t in touched)
        in_scope = bool(all_known or hit or uncertain_hit or scopes or u["path"] in touched
                        or (scope_paths and any(u["path"].startswith(sp) for sp in scope_paths)))
        if only is not None:
            in_scope = u["id"] in only
        state, reasons = ev["state"], list(ev["reasons"])
        if state is None:
            cls = "NEW"
            why = [f"renamed from {renamed[u['path']]}; old evidence is not transferable"] if u["path"] in renamed else ["no evidence has ever been recorded for this test"]
        elif state == "VALID":
            cls, why = "REUSED", ["all fingerprints match recorded evidence"]
            if any(s.get("always_rerun_on_change") for s in scopes):
                cls, why = "REQUIRED_REGRESSION", [f"security scope '{s['name']}' changed and is always_rerun_on_change" for s in scopes if s.get("always_rerun_on_change")]
        else:
            cls, why = "AFFECTED", [r["detail"] for r in reasons] or [f"evidence state {state}"]
            if scopes:
                cls = "REQUIRED_REGRESSION"
                why = [f"security scope '{s['name']}' changed" for s in scopes] + why
        if hit and cls not in ("REUSED", "NEW"):
            why.append("changed in this change set: " + ", ".join(hit[:3]) + (f" (+{len(hit) - 3} more)" if len(hit) > 3 else ""))
        block = mf.capability(ctx.root, pr) if cls in RUNNABLE else None
        if block:
            cls, why = "BLOCKED", [f"cannot run: {block}"]
        out.append({
            "id": u["id"], "profile": u["profile"], "path": u["path"], "classification": cls, "state": state or "NONE",
            "selected": cls in RUNNABLE and in_scope, "in_scope": in_scope,
            "reason": ",".join(sorted({r["kind"] for r in reasons})) or ("new" if cls == "NEW" else cls.lower()),
            "explanation": "; ".join(why), "reasons": reasons, "security_scopes_triggered": [s["name"] for s in scopes],
        })
    ids = {u["id"] for u in units}
    profiles = {u["profile"] for u in units}
    orphans = []
    if not getattr(store, "corrupt", False):
        for tid in store.test_ids():
            if tid not in ids and tid.split(":", 1)[0] in profiles:
                orphans.append({"id": tid, "explanation": "test file no longer exists (deleted or renamed); evidence retained but unusable"})
    counts: dict = {}
    for r in out:
        counts[r["classification"]] = counts.get(r["classification"], 0) + 1
    return {"hash_cache": bool(ctx.use_cache), "counts": counts, "selected_count": sum(r["selected"] for r in out), "units": out, "orphans": orphans,
            "changes": [{"status": c["status"], "path": c["path"], "old": c["old"]} for c in changes], "warnings": warnings}


def format_human(p: dict, verbose=False, limit=40) -> str:
    lines = [f"Changes: {len(p['changes'])} file(s)   Units evaluated: {len(p['units'])}   Selected to run: {p['selected_count']}"]
    lines.append("Hash cache: " + ("IN USE (size/mtime/ctime/inode keyed; `run` always re-hashes)" if p.get("hash_cache") else "bypassed (every file re-hashed)"))
    lines.append("Classification: " + (", ".join(f"{k}={v}" for k, v in sorted(p["counts"].items())) or "none"))
    lines += [f"WARNING: {w}" for w in p["warnings"]]
    shown = [u for u in p["units"] if u["selected"]] + [u for u in p["units"] if not u["selected"] and u["classification"] != "REUSED"]
    for u in shown[:limit if not verbose else None]:
        lines.append(f"  [{u['classification']:<19}] {'RUN ' if u['selected'] else 'skip'} {u['id']}\n      {u['explanation'][:300]}")
    if len(shown) > limit and not verbose:
        lines.append(f"  ... {len(shown) - limit} more (use --json or --verbose)")
    reused = [u for u in p["units"] if u["classification"] == "REUSED"]
    lines.append(f"Reused without execution: {len(reused)}")
    if verbose:
        lines += [f"  [REUSED] {u['id']}" for u in reused]
    lines += [f"  [ORPHAN] {o['id']}: {o['explanation']}" for o in p["orphans"][:limit]]
    return "\n".join(lines)
