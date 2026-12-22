"""Manifest (``.aurora/testing/manifest.toml``) loading, test discovery and command construction.

Commands are argv *lists* taken from the manifest only.  They are rebuilt from the manifest on every
run/validation; a command stored in an evidence record is compared (by hash) and never executed.
Placeholders: {python} {junit} {json_out} {files} {pg_runner}.
"""
from __future__ import annotations

import os
import shutil
import sys
import tomllib
from pathlib import Path

from .fingerprint import expand, glob_match
from .schema import sha256_obj

MANIFEST_REL = ".aurora/testing/manifest.toml"
KINDS = ("pytest", "vitest", "tsc")


class ManifestError(Exception):
    pass


def load(root: Path) -> dict:
    p = Path(root) / MANIFEST_REL
    try:
        m = tomllib.loads(p.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ManifestError(f"cannot read {MANIFEST_REL}: {e}") from e
    m.setdefault("settings", {}).setdefault("max_age_days", 30)
    m.setdefault("security_scopes", [])
    m.setdefault("dependencies", [])
    profs = m.get("profiles")
    if not isinstance(profs, dict) or not profs:
        raise ManifestError("manifest has no [profiles]")
    for name, pr in profs.items():
        if pr.get("kind") not in KINDS:
            raise ManifestError(f"profile {name}: kind must be one of {KINDS}")
        argv = pr.get("argv")
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
            raise ManifestError(f"profile {name}: argv must be a non-empty list of strings (no shell strings)")
        pr["name"] = name
        pr.setdefault("cwd", ".")
        pr.setdefault("env", {})
        pr.setdefault("timeout_s", 1800)
        pr.setdefault("max_age_days", m["settings"]["max_age_days"])
        for k in ("test_globs", "python_roots", "config_files", "dependency_files", "extra_dependency_globs",
                  "extra_python_entries", "requires_env", "env_presence", "env_hashed", "unit_files", "dep_globs"):
            pr.setdefault(k, [])
    return m


def discover(root: Path, manifest: dict, profiles=None) -> list:
    """All known test units, deterministically ordered: [{id, profile, path}]."""
    units = []
    for name, pr in sorted(manifest["profiles"].items()):
        if profiles and name not in profiles:
            continue
        paths = pr["unit_files"] if pr["kind"] == "tsc" else expand(root, pr["test_globs"])
        units += [{"id": f"{name}:{p}", "profile": name, "path": p} for p in sorted(paths)]
    return units


def capability(root: Path, pr: dict):
    """None if the profile can run here, else a human reason (=> BLOCKED; never guessed)."""
    for var in pr["requires_env"]:
        v = os.environ.get(var)
        if not v:
            return f"environment variable {var} is not set"
        if var.endswith("_RUNNER") and not Path(v).is_file():
            return f"{var} does not point to an existing file"
    if pr["kind"] in ("vitest", "tsc"):
        if not shutil.which("node") or not shutil.which("npx"):
            return "node/npx not found on PATH"
        if not (Path(root) / "frontend" / "node_modules").is_dir():
            return "frontend/node_modules missing (run npm ci)"
    return None


def rel_to_cwd(pr: dict, path: str) -> str:
    cwd = pr["cwd"]
    return path if cwd in (".", "") else os.path.relpath(path, cwd).replace("\\", "/")


def command_template(pr: dict, test_paths) -> list:
    """argv with {junit}/{json_out}/{python}/{pg_runner} left symbolic (stable across machines) and {files} expanded."""
    out = []
    for a in pr["argv"]:
        out += [rel_to_cwd(pr, p) for p in test_paths] if a == "{files}" else [a]
    return out


def command_hash(pr: dict, test_paths) -> str:
    return sha256_obj({"argv": command_template(pr, test_paths), "cwd": pr["cwd"], "env": pr["env"], "kind": pr["kind"]})


def expand_command(pr: dict, argv: list, junit: str, json_out: str) -> list:
    sub = {"{python}": sys.executable, "{junit}": junit, "{json_out}": json_out, "{pg_runner}": os.environ.get("AURORA_TEST_PG_RUNNER", "")}
    out = []
    for a in argv:
        for k, v in sub.items():
            a = a.replace(k, v)
        out.append(a)
    if out and out[0] in ("npx", "node"):
        out[0] = shutil.which(out[0]) or out[0]  # resolves npx.cmd on Windows
    return out


def scopes_for(manifest: dict, path: str) -> list:
    return sorted(s["name"] for s in manifest["security_scopes"] if glob_match(path, s.get("tests", [])))
