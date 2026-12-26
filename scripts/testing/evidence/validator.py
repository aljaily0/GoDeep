"""Fingerprint computation and evidence validity (the trust core).

``Context.fingerprint(unit)`` computes everything a result could depend on *now*.  ``evaluate`` compares a
stored record against it.  A record is VALID only if ALL hold: it parses, passes the schema, its record_hash
matches, its signature verifies (mandatory for imported records), it belongs to this repository, the last
result was PASSED, the command we would run now hashes identically, the test file bytes, the recomputed
transitive dependency set (membership AND content), config files, environment facts and lockfiles are
unchanged, the dependency analysis is not uncertain, and the record has not expired.  Everything else is
INVALIDATED / EXPIRED / FAILED / BLOCKED / UNKNOWN with explicit reasons.  The commit SHA never matters.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from . import manifest as mf
from . import schema
from .changes import repo_identity
from .deps_python import PyGraph, conftest_chain, init_chain
from .deps_ts import DepsUnavailable, TsGraph
from .fingerprint import Hasher, diff_facts, env_facts, env_hash, expand, glob_match
from .schema import sha256_obj

KEY_ENV = "AURORA_TEST_EVIDENCE_KEY"


def _r(kind, detail):
    return {"kind": kind, "detail": detail}


class Context:
    def __init__(self, root, manifest, store=None, use_cache=True):
        self.root, self.manifest = root, manifest
        self.use_cache = use_cache  # False => every file is re-hashed (mandatory for `run`)
        self.hasher = Hasher(root, store if use_cache else None)
        self.identity = repo_identity(root)
        self._graphs, self._fps, self._expanded = {}, {}, {}
        self.max_hours_skew = 24

    @property
    def key(self):
        return os.environ.get(KEY_ENV) or None

    def profile(self, name):
        return self.manifest["profiles"][name]

    def _extra_deps(self, pr, path):
        """Files a test depends on by manifest declaration: profile extras, [[dependencies]], security scopes."""
        globs = list(pr["extra_dependency_globs"])
        for d in self.manifest["dependencies"]:
            if glob_match(path, d.get("tests", [])):
                globs += d.get("files", [])
        for s in self.manifest["security_scopes"]:
            if glob_match(path, s.get("tests", [])):
                globs += s.get("globs", [])
        out = set()
        for g in globs:
            if g not in self._expanded:
                self._expanded[g] = expand(self.root, [g])
            out.update(self._expanded[g])
        return sorted(out)

    def fingerprint(self, unit) -> dict:
        if unit["id"] in self._fps:
            return self._fps[unit["id"]]
        pr, path, h = self.profile(unit["profile"]), unit["path"], self.hasher
        unavailable, uncertain, deps, config = None, [], [], list(pr["config_files"])
        try:
            if pr["kind"] == "tsc":
                deps = expand(self.root, pr["dep_globs"])
            elif pr["kind"] == "pytest":
                g = self._graphs.setdefault(pr["name"], PyGraph(self.root, pr["python_roots"]))
                conf = conftest_chain(self.root, path) + init_chain(self.root, path)  # package markers are inputs too
                config += conf
                files, uncertain = g.closure([path, *conf, *pr["extra_python_entries"]])
                deps = [f for f in files if f != path and f not in conf]
            else:
                g = self._graphs.setdefault("ts", TsGraph(self.root))
                files, uncertain = g.closure([path])
                deps = [f for f in files if f != path]
            deps = sorted(set(deps) | set(self._extra_deps(pr, path)))
        except DepsUnavailable as e:
            unavailable = str(e)
        dmap, cmap, lmap = h.files(deps), h.files(config), h.files(pr["dependency_files"])
        facts = env_facts(pr, h, self.manifest.get("environment", {}))
        fp = {
            "test_source_hash": h.file(path) or "MISSING", "deps": dmap, "deps_hash": sha256_obj(dmap), "deps_uncertain": uncertain,
            "config_files": cmap, "config_hash": sha256_obj(cmap), "env_facts": facts, "env_hash": env_hash(facts),
            "dependency_files": lmap, "dependency_fingerprint": sha256_obj(lmap),
            "security_scope": mf.scopes_for(self.manifest, path), "command": mf.command_template(pr, [path]),
            "command_hash": mf.command_hash(pr, [path]), "unavailable": unavailable,
        }
        self._fps[unit["id"]] = fp
        return fp

    def select_record(self, rows):
        """rows: [(informational, record|None)] newest-inserted first -> (record|None, note|None).

        * unverifiable imported (informational) records never shadow a trusted record;
        * any unreadable trusted row makes the answer UNKNOWN (never silently skipped);
        * local records win over imported ones; within a pool the newest ``started_at`` wins;
        * if another record with IDENTICAL input fingerprints failed, the failure wins (flaky => not reusable).
        """
        if not rows:
            return None, None
        trusted = [r for inf, r in rows if not inf]
        if not trusted:
            return rows[0][1], "only unverified imported evidence exists (informational, no trusted signature)"
        if any(r is None for r in trusted):
            return None, "a stored evidence row is unreadable"
        local = [r for r in trusted if r.get("source") == "local"]
        pool = local or trusted
        best = max(pool, key=lambda r: str(r.get("started_at", "")))  # ties keep the newest insertion
        if best.get("result") == "PASSED":
            fk = _fp_key(best)
            for r in trusted:
                if r is not best and r.get("result") in ("FAILED", "ERROR") and _fp_key(r) == fk:
                    return r, None
        return best, None


_FP_FIELDS = ("test_source_hash", "deps_hash", "config_hash", "env_hash", "dependency_fingerprint", "command_hash")


def _fp_key(r):
    return tuple(r.get(k) for k in _FP_FIELDS)


def _diff_map(old: dict, new: dict, root, kind, label) -> list:
    out = []
    for f in sorted(old):
        cur = new.get(f)
        if cur is None:
            out.append(_r(f"{kind}-removed", f"{label} no longer in dependency closure: {f}" if (root / f).exists() else f"{label} deleted: {f}"))
        elif cur != old[f]:
            out.append(_r(f"{kind}-changed", f"{label} changed: {f}"))
    out += [_r(f"{kind}-added", f"new {label} in closure: {f}") for f in sorted(set(new) - set(old))]
    return out


def evaluate(ctx: Context, unit: dict, rows: list, now: float | None = None) -> dict:
    """-> {state, reasons:[{kind,detail}], record, fingerprint}.  state None means 'no evidence ever' (NEW)."""
    rec, note = ctx.select_record(rows)
    if not rows:
        return {"state": None, "reasons": [], "record": None}
    def out(state, reasons, r=rec):
        return {"state": state, "reasons": reasons, "record": r}
    if rec is None:
        return out("UNKNOWN", [_r("unreadable", note or "unreadable record")])
    if note:
        return out("UNKNOWN", [_r("informational", note)])
    errs = schema.validate(rec)
    if errs:
        return out("UNKNOWN", [_r("schema", "schema violation: " + "; ".join(errs[:3]))])
    if schema.record_hash(rec) != rec["record_hash"]:
        return out("UNKNOWN", [_r("tampered", "record_hash mismatch (record modified or corrupt)")])
    imported = rec["source"] != "local"
    if imported and not ctx.key:
        return out("UNKNOWN", [_r("unsigned", f"imported evidence needs {KEY_ENV} to be verified")])
    if ctx.key:  # a configured key makes signatures mandatory for local records too
        if not rec.get("hmac"):
            return out("UNKNOWN", [_r("unsigned", f"{KEY_ENV} is set but the record carries no HMAC")])
        if not schema.verify_sig(ctx.key, rec):
            return out("UNKNOWN", [_r("bad-signature", "HMAC verification failed")])
    if rec["repo_identity"] != ctx.identity:
        return out("INVALIDATED", [_r("repo", "record belongs to a different repository")])
    if rec["test_id"] != unit["id"]:
        return out("UNKNOWN", [_r("identity", "record test_id does not match requested unit")])
    if rec["result"] in ("FAILED", "ERROR"):
        return out("FAILED", [_r("failed", f"last recorded result was {rec['result']} ({rec['failure_class'] or 'unclassified'})")])
    if rec["result"] == "BLOCKED":
        return out("BLOCKED", [_r("blocked", "last run was blocked by a missing capability")])
    if rec["result"] != "PASSED":
        return out("UNKNOWN", [_r("no-pass", f"last result {rec['result']} is not a pass")])
    fp = ctx.fingerprint(unit)
    if fp["unavailable"]:
        return out("UNKNOWN", [_r("deps-unavailable", fp["unavailable"])])
    if fp["deps_uncertain"]:
        return out("UNKNOWN", [_r("deps-uncertain", w) for w in fp["deps_uncertain"][:5]])
    reasons = []
    if rec["command_hash"] != fp["command_hash"]:
        reasons.append(_r("command-changed", "test command definition changed in manifest"))
    if rec["test_source_hash"] != fp["test_source_hash"]:
        reasons.append(_r("test-changed", f"test file changed: {unit['path']}"))
    reasons += _diff_map(rec["deps"], fp["deps"], ctx.root, "dep", "dependency")
    reasons += _diff_map(rec["config_files"], fp["config_files"], ctx.root, "config", "config file")
    reasons += _diff_map(rec["dependency_files"], fp["dependency_files"], ctx.root, "lock", "lock/requirements file")
    if rec["env_hash"] != fp["env_hash"]:
        reasons += [_r("env-changed", d) for d in (diff_facts(rec["env_facts"], fp["env_facts"]) or ["environment fingerprint changed"])]
    t = now if now is not None else time.time()
    try:
        started = datetime.fromisoformat(rec["started_at"].replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return out("UNKNOWN", [_r("schema", "unparsable started_at")])
    if started > t + ctx.max_hours_skew * 3600:
        return out("UNKNOWN", [_r("clock", "record timestamp is in the future")])
    age = (t - started) / 86400
    max_age = ctx.profile(unit["profile"])["max_age_days"]
    if age > max_age:
        if reasons:
            reasons.append(_r("expired", f"also expired ({age:.0f}d > {max_age}d)"))
        else:
            return out("EXPIRED", [_r("expired", f"evidence is {age:.0f} days old (max {max_age}d)")])
    return out("INVALIDATED", reasons) if reasons else out("VALID", [])
