"""Isolated git workspace for one execution.

The SOURCE repository is only read (``git clone --no-local --no-hardlinks --no-checkout``). All work happens in a clone
under ``workspace_root``. Every git call is an argv list with a timeout and a scrubbed environment (no system/global
config, no hooks, no prompts, no filters). There is NO commit and NO push: the result is a git tree id.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aurora.swe_patch import PatchError, SnapshotError, apply_diff, parse_unified_diff, tree_digest

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$")
_REV = re.compile(r"^[0-9a-fA-F]{7,64}$")
GIT_TIMEOUT_SECONDS = 120.0
MARKER = "workspace.json"
APPLYING = "applying.json"
FINAL = "result.json"


class WorkspaceError(Exception):
    """Stable ``code``: repository_not_versioned, revision_not_found, workspace_unsafe, workspace_conflict,
    workspace_failed, patch_invalid, result_conflict, result_mismatch, workspace_dirty, git_unavailable."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}"[:300])
        self.code = code


@dataclass(frozen=True)
class PreparedWorkspace:
    root: Path               # workspace_root (resolved)
    run_dir: Path            # root/[tenant/]task-<t>/exec-<e>
    checkout: Path           # run_dir/checkout (git work tree, branch checked out)
    source: Path
    base_commit: str         # full commit id
    base_tree_digest: str    # swe_patch.tree_digest of the pristine checkout (.git excluded)
    branch: str
    task_id: str
    execution_id: str
    tenant_id: str | None = None
    git: str = "git"


def _ident(kind: str, value: Any) -> str:
    s = str(value)
    if not _ID.fullmatch(s):
        raise WorkspaceError("workspace_unsafe", f"invalid {kind}")
    return s


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "COMSPEC", "PATHEXT", "WINDIR")}
    home.mkdir(parents=True, exist_ok=True)
    env.update(HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", GIT_ATTR_NOSYSTEM="1",
               GIT_ALLOW_PROTOCOL="file", LC_ALL="C", GIT_OPTIONAL_LOCKS="0")
    return env


def _git(args: list[str], *, cwd: Path | None, env: dict[str, str], hooks: Path | None, git: str = "git",
         timeout: float = GIT_TIMEOUT_SECONDS, input_text: str | None = None) -> str:
    cmd = [git]
    if hooks is not None:
        cmd += ["-c", f"core.hooksPath={hooks}"]
    cmd += ["-c", "core.autocrlf=false", "-c", "core.fsmonitor=false", "-c", "core.symlinks=true",
            "-c", "protocol.version=2", *args]
    try:
        done = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=False, shell=False, input=input_text)
    except FileNotFoundError as exc:
        raise WorkspaceError("git_unavailable", "git executable not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise WorkspaceError("workspace_failed", f"git {args[0]} timed out") from exc
    if done.returncode != 0:
        raise _GitFailed(args[0], done.returncode, (done.stderr or "")[-300:])
    return done.stdout


class _GitFailed(Exception):
    def __init__(self, op: str, rc: int, err: str) -> None:
        super().__init__(f"git {op} failed rc={rc}: {err}")
        self.op, self.rc, self.err = op, rc, err


def _real(p: Path) -> Path:
    return Path(os.path.realpath(p))


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _rmtree(path: Path) -> None:
    def onerror(func, p, _exc):            # git object files are read-only on Windows
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if path.is_symlink():
        path.unlink()
        return
    shutil.rmtree(path, onerror=onerror)


def prepare_workspace(source: str | Path, commit: str, workspace_root: str | Path, *, task_id: Any,
                      execution_id: Any, tenant_id: Any | None = None, git: str = "git",
                      timeout_seconds: float = GIT_TIMEOUT_SECONDS) -> PreparedWorkspace:
    """Clone ``source`` read-only into ``workspace_root/[tenant/]task-<t>/exec-<e>/checkout`` and check out branch
    ``aurora/task-<t>-exec-<e>`` at ``commit``. Idempotent per execution: an already prepared workspace at the same commit is
    reused; a different commit is refused (``workspace_conflict``)."""
    t, e = _ident("task id", task_id), _ident("execution id", execution_id)
    tenant = _ident("tenant id", tenant_id) if tenant_id is not None else None
    if not isinstance(commit, str) or not _REV.fullmatch(commit):
        raise WorkspaceError("revision_not_found", "commit must be a hexadecimal revision id")
    src = Path(source)
    if not src.is_dir():
        raise WorkspaceError("repository_not_versioned", "source is not a directory")
    src, root_in = _real(src), Path(workspace_root)
    if not root_in.is_dir():
        raise WorkspaceError("workspace_unsafe", "workspace root must exist")
    root = _real(root_in)
    if root == src or _inside(root, src) or _inside(src, root):
        raise WorkspaceError("workspace_unsafe", "workspace root and source repository must be disjoint")
    run_dir = root / tenant / f"task-{t}" / f"exec-{e}" if tenant else root / f"task-{t}" / f"exec-{e}"
    branch = f"aurora/task-{t}-exec-{e}"
    home, hooks = run_dir / ".home", run_dir / ".nohooks"
    checkout = run_dir / "checkout"

    # the source must be the top level of a git work tree (a subdirectory of a repository is not accepted)
    scratch_home = Path(tempfile.mkdtemp(prefix="aurora-gitprobe-"))
    try:
        senv = _env(scratch_home)
        try:
            top = _git(["rev-parse", "--show-toplevel"], cwd=src, env=senv, hooks=None, git=git,
                       timeout=timeout_seconds).strip()
        except _GitFailed:
            raise WorkspaceError("repository_not_versioned", "source is not a git repository") from None
        try:
            full = _git(["rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"], cwd=src, env=senv, hooks=None,
                        git=git, timeout=timeout_seconds).strip()
        except _GitFailed:
            raise WorkspaceError("revision_not_found", "commit does not exist in the source repository") from None
        if _real(Path(top)) != src:
            raise WorkspaceError("repository_not_versioned", "source is not the top level of a git repository")
    finally:
        shutil.rmtree(scratch_home, ignore_errors=True)

    marker = run_dir / MARKER
    if run_dir.exists():
        if run_dir.is_symlink() or not _inside(_real(run_dir), root):
            raise WorkspaceError("workspace_unsafe", "run directory escapes the workspace root")
        if marker.is_file():
            rec = json.loads(marker.read_text(encoding="utf-8"))
            if rec.get("base_commit") != full or rec.get("source") != str(src):
                raise WorkspaceError("workspace_conflict", "execution already prepared for a different revision")
            return PreparedWorkspace(root, run_dir, checkout, src, full, rec["base_tree_digest"], branch, t, e,
                                     tenant, git)
        _rmtree(run_dir)                      # half-prepared (crashed) run: our own directory, start over
    run_dir.mkdir(parents=True)
    hooks.mkdir()
    env = _env(home)
    try:
        try:
            _git(["clone", "--no-local", "--no-hardlinks", "--no-checkout", f"--template={hooks}", "--", str(src),
                  str(checkout)], cwd=run_dir, env=env, hooks=hooks, git=git, timeout=timeout_seconds)
            _git(["config", "core.hooksPath", str(hooks)], cwd=checkout, env=env, hooks=hooks, git=git)
            _git(["checkout", "-q", "-b", branch, full], cwd=checkout, env=env, hooks=hooks, git=git,
                 timeout=timeout_seconds)
            head = _git(["rev-parse", "HEAD"], cwd=checkout, env=env, hooks=hooks, git=git).strip()
            if head != full:
                raise WorkspaceError("workspace_failed", "checked out HEAD is not the requested commit")
            if _git(["status", "--porcelain"], cwd=checkout, env=env, hooks=hooks, git=git).strip():
                raise WorkspaceError("workspace_failed", "fresh checkout is not clean")
        except _GitFailed as exc:
            code = "revision_not_found" if exc.op == "checkout" else "workspace_failed"
            raise WorkspaceError(code, f"git {exc.op} failed") from None
        try:
            digest = tree_digest(checkout)
        except SnapshotError as exc:
            raise WorkspaceError("workspace_failed", f"repository cannot be snapshotted: {exc}") from None
        marker.write_text(json.dumps({"base_commit": full, "source": str(src), "branch": branch,
                                      "base_tree_digest": digest}), encoding="utf-8")
    except BaseException:
        _rmtree(run_dir)
        raise
    return PreparedWorkspace(root, run_dir, checkout, src, full, digest, branch, t, e, tenant, git)


def _ws_env(ws: PreparedWorkspace) -> tuple[dict[str, str], Path]:
    hooks = ws.run_dir / ".nohooks"
    hooks.mkdir(exist_ok=True)
    return _env(ws.run_dir / ".home"), hooks


def _has_dot_git(path: str) -> bool:
    return any(seg.casefold() in (".git", "git~1") for seg in path.split("/"))


def finalize_result(ws: PreparedWorkspace, diff: str, *, timeout_seconds: float = GIT_TIMEOUT_SECONDS) -> dict:
    """Apply the validated unified diff ONCE to the checkout, stage it and return ``{"result_tree", "files", ...}``.
    A second call with the same diff returns the recorded result without re-applying; a different diff is refused
    (``result_conflict``). No commit, no push."""
    if not isinstance(diff, str) or not diff:
        raise WorkspaceError("patch_invalid", "empty diff")
    sha = hashlib.sha256(diff.encode("utf-8")).hexdigest()
    run_dir = ws.run_dir
    if not _inside(_real(run_dir), ws.root) or run_dir.is_symlink() or not (run_dir / MARKER).is_file():
        raise WorkspaceError("workspace_unsafe", "workspace is not prepared")
    final, applying = run_dir / FINAL, run_dir / APPLYING
    if final.is_file():
        rec = json.loads(final.read_text(encoding="utf-8"))
        if rec["diff_sha256"] != sha:
            raise WorkspaceError("result_conflict", "a different diff was already applied to this workspace")
        return {**rec, "replayed": True}
    try:
        patches = parse_unified_diff(diff)
    except PatchError as exc:
        raise WorkspaceError("patch_invalid", str(exc)) from None
    if any(_has_dot_git(p.path) for p in patches):
        raise WorkspaceError("patch_invalid", "patch touches version-control internals")
    env, hooks = _ws_env(ws)
    g = dict(cwd=ws.checkout, env=env, hooks=hooks, git=ws.git, timeout=timeout_seconds)
    try:
        status = _git(["status", "--porcelain"], **g).strip()
        if applying.is_file():                          # crashed mid-way before: reset OUR checkout to the base
            prev = json.loads(applying.read_text(encoding="utf-8"))
            if prev["diff_sha256"] != sha:
                raise WorkspaceError("result_conflict", "a different diff was already being applied")
            _git(["reset", "-q", "--hard", ws.base_commit], **g)
            _git(["clean", "-qfdx"], **g)
        elif status:
            raise WorkspaceError("workspace_dirty", "checkout has modifications before the patch was applied")
        applying.write_text(json.dumps({"diff_sha256": sha}), encoding="utf-8")
        try:
            apply_diff(ws.checkout, diff)
        except (PatchError, OSError) as exc:
            _git(["reset", "-q", "--hard", ws.base_commit], **g)
            applying.unlink(missing_ok=True)
            raise WorkspaceError("patch_invalid", str(exc)) from None
        _git(["add", "-A"], **g)
        tree = _git(["write-tree"], **g).strip()
        staged = sorted(x for x in _git(["diff", "--cached", "--name-only", "-z"], **g).split("\x00") if x)
    except _GitFailed as exc:
        raise WorkspaceError("workspace_failed", f"git {exc.op} failed") from None
    expected = sorted(p.path for p in patches)
    if staged != expected:
        raise WorkspaceError("result_mismatch", "files changed in the checkout differ from the diff")
    files = [{"path": p.path, "change": "added" if p.is_new else "deleted" if p.is_delete else "modified",
              "additions": p.added, "deletions": p.removed} for p in sorted(patches, key=lambda x: x.path)]
    rec = {"result_tree": tree, "files": files, "diff_sha256": sha, "base_commit": ws.base_commit,
           "branch": ws.branch}
    final.write_text(json.dumps(rec), encoding="utf-8")
    return {**rec, "replayed": False}


def cleanup(ws: PreparedWorkspace) -> None:
    """Remove the run directory. Refuses anything that does not resolve inside the workspace root; symlinks are
    unlinked, never followed."""
    run_dir = ws.run_dir
    if not os.path.lexists(run_dir):
        return
    if run_dir.is_symlink():
        run_dir.unlink()
        return
    real = _real(run_dir)
    if real == ws.root or not _inside(real, ws.root):
        raise WorkspaceError("workspace_unsafe", "refusing to remove a directory outside the workspace root")
    _rmtree(run_dir)
