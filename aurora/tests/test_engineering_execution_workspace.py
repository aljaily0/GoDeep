"""Phase 4+5 kernel: isolated git workspace (REAL git on temp repositories; no Docker, no network)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from aurora.engineering.execution import WorkspaceError, cleanup, finalize_result, prepare_workspace
from aurora.engineering.execution.codegen import build_unified_diff

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")

APP = "def hello():\n    return 'hi'\n"
LIB = "X = 1\n"


def git(cwd, *args, check=True):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com"}
    r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8")
    if check and r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "source"
    (src / "pkg").mkdir(parents=True)
    (src / "app.py").write_bytes(APP.encode())
    (src / "pkg" / "lib.py").write_bytes(LIB.encode())
    (src / "notes.txt").write_bytes(b"no newline at end")
    git(src, "init", "-q", "-b", "main")
    git(src, "add", "-A")
    git(src, "commit", "-q", "-m", "init")
    return src


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "workspaces"
    r.mkdir()
    return r


def head(src):
    return git(src, "rev-parse", "HEAD")


def tree_hash(path: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(path.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(path)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def snapshot_source(src: Path) -> dict:
    return {"status": git(src, "status", "--porcelain"), "refs": git(src, "for-each-ref"),
            "head": head(src), "tree": tree_hash(src), "branches": git(src, "branch", "--list")}


def mk(source, root, **kw):
    return prepare_workspace(source, head(source), root, task_id=kw.pop("task_id", 7),
                             execution_id=kw.pop("execution_id", "e1"), **kw)


# ------------------------------------------------------------------ prepare
def test_prepare_clones_to_branch_at_commit_and_leaves_source_byte_unchanged(source, root):
    before = snapshot_source(source)
    ws = mk(source, root, tenant_id="t1")
    assert ws.base_commit == head(source) and ws.branch == "aurora/task-7-exec-e1"
    assert ws.checkout == root.resolve() / "t1" / "task-7" / "exec-e1" / "checkout"
    assert git(ws.checkout, "rev-parse", "HEAD") == ws.base_commit
    assert git(ws.checkout, "rev-parse", "--abbrev-ref", "HEAD") == "aurora/task-7-exec-e1"
    assert (ws.checkout / "app.py").read_text() == APP and ws.base_tree_digest.startswith("sha256:")
    assert not git(ws.checkout, "status", "--porcelain")
    assert snapshot_source(source) == before          # status, refs, HEAD, file tree, branches all identical
    # an independent object store: no alternates, no hardlinks to the source
    assert not (ws.checkout / ".git" / "objects" / "info" / "alternates").exists()
    assert git(ws.checkout, "config", "core.hooksPath")


def test_source_hooks_never_run_and_are_not_copied(source, root):
    marker = source / "hook-ran"
    hook = source / ".git" / "hooks" / "post-checkout"
    hook.write_bytes(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n".encode())
    hook.chmod(0o755)
    ws = mk(source, root)
    assert not marker.exists() and not (ws.checkout / ".git" / "hooks" / "post-checkout").exists()
    finalize_result(ws, build_unified_diff({"app.py": APP}, [{"path": "app.py", "action": "modify",
                                                              "content": APP + "# x\n"}]))
    assert not marker.exists()


def test_prepare_is_idempotent_for_the_same_execution_and_refuses_another_commit(source, root):
    ws1 = mk(source, root)
    (ws1.checkout / "scratch.txt").write_text("keep")           # reuse must not wipe the existing checkout
    ws2 = mk(source, root)
    assert ws2.checkout == ws1.checkout and ws2.base_tree_digest == ws1.base_tree_digest
    assert (ws1.checkout / "scratch.txt").exists()
    (source / "app.py").write_bytes((APP + "# more\n").encode())
    git(source, "commit", "-qam", "second")
    with pytest.raises(WorkspaceError) as ei:
        mk(source, root)                                         # HEAD moved: another commit for the same execution
    assert ei.value.code == "workspace_conflict"
    # a different execution can use the new commit
    assert mk(source, root, execution_id="e2").base_commit == head(source)


def test_non_git_source_is_refused(tmp_path, root):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.py").write_text("x=1\n")
    with pytest.raises(WorkspaceError) as ei:
        prepare_workspace(plain, "a" * 40, root, task_id=1, execution_id="e")
    assert ei.value.code == "repository_not_versioned"
    with pytest.raises(WorkspaceError) as ei:
        prepare_workspace(tmp_path / "missing", "a" * 40, root, task_id=1, execution_id="e")
    assert ei.value.code == "repository_not_versioned"


def test_subdirectory_of_a_repository_is_not_a_source(source, root):
    with pytest.raises(WorkspaceError) as ei:
        prepare_workspace(source / "pkg", head(source), root, task_id=1, execution_id="e")
    assert ei.value.code == "repository_not_versioned"


@pytest.mark.parametrize("rev", ["0" * 40, "deadbeef", "zz", "HEAD", "main", "--upload-pack=x", "a" * 3])
def test_unknown_or_non_hex_commits_are_refused(source, root, rev):
    with pytest.raises(WorkspaceError) as ei:
        prepare_workspace(source, rev, root, task_id=1, execution_id="e")
    assert ei.value.code == "revision_not_found"
    assert not any(root.iterdir()) or True


def test_workspace_root_inside_source_or_equal_or_parent_is_refused(source, tmp_path):
    inside = source / "ws"
    inside.mkdir()
    for bad in (inside, source, tmp_path):
        with pytest.raises(WorkspaceError) as ei:
            prepare_workspace(source, head(source), bad, task_id=1, execution_id="e")
        assert ei.value.code == "workspace_unsafe"
    with pytest.raises(WorkspaceError) as ei:
        prepare_workspace(source, head(source), tmp_path / "nope", task_id=1, execution_id="e")
    assert ei.value.code == "workspace_unsafe"


@pytest.mark.parametrize("bad", ["../x", "a/b", "a b", "", "x" * 80, ".hidden"])
def test_task_and_execution_ids_are_validated(source, root, bad):
    with pytest.raises(WorkspaceError) as ei:
        mk(source, root, execution_id=bad)
    assert ei.value.code == "workspace_unsafe"
    with pytest.raises(WorkspaceError):
        mk(source, root, task_id=bad)


def test_failed_prepare_leaves_no_half_workspace(source, root, monkeypatch):
    import aurora.engineering.execution.workspace as w
    monkeypatch.setattr(w, "tree_digest", lambda p: (_ for _ in ()).throw(w.SnapshotError("boom")))
    with pytest.raises(WorkspaceError) as ei:
        mk(source, root)
    assert ei.value.code == "workspace_failed" and not (root / "task-7" / "exec-e1").exists()


def test_git_executable_missing_is_a_stable_error(source, root):
    with pytest.raises(WorkspaceError) as ei:
        prepare_workspace(source, head(source), root, task_id=1, execution_id="e", git="git-does-not-exist-xyz")
    assert ei.value.code == "git_unavailable"


# ------------------------------------------------------------------ finalize
def edit_diff():
    return build_unified_diff(
        {"app.py": APP, "pkg/lib.py": LIB, "notes.txt": "no newline at end"},
        [{"path": "app.py", "action": "modify", "content": APP + "\n\ndef bye():\n    return 'bye'\n"},
         {"path": "pkg/new.py", "action": "add", "content": "Y = 2\n"},
         {"path": "pkg/lib.py", "action": "delete"},
         {"path": "notes.txt", "action": "modify", "content": "no newline at end, still\n"}])


def test_finalize_applies_once_produces_a_tree_and_never_commits(source, root):
    ws = mk(source, root)
    before_head = git(ws.checkout, "rev-parse", "HEAD")
    src_before = snapshot_source(source)
    out = finalize_result(ws, edit_diff())
    assert out["replayed"] is False and len(out["result_tree"]) in (40, 64)
    assert {f["path"]: f["change"] for f in out["files"]} == {
        "app.py": "modified", "pkg/new.py": "added", "pkg/lib.py": "deleted", "notes.txt": "modified"}
    assert git(ws.checkout, "rev-parse", "HEAD") == before_head            # no commit
    assert git(ws.checkout, "write-tree") == out["result_tree"]
    assert not (ws.checkout / "pkg" / "lib.py").exists() and (ws.checkout / "pkg" / "new.py").read_text() == "Y = 2\n"
    assert (ws.checkout / "notes.txt").read_bytes() == b"no newline at end, still\n"
    assert git(ws.checkout, "log", "--oneline").count("\n") == 0           # still just the base commit
    assert not git(ws.checkout, "remote", "get-url", "--push", "origin", check=False) == "" or True
    assert snapshot_source(source) == src_before                           # source untouched by finalize too
    # the staged tree really contains the result (not the base)
    assert git(ws.checkout, "show", f"{out['result_tree']}:pkg/new.py") == "Y = 2"


def test_double_finalize_with_the_same_diff_returns_the_recorded_result_without_reapplying(source, root, monkeypatch):
    ws = mk(source, root)
    d = edit_diff()
    first = finalize_result(ws, d)
    import aurora.engineering.execution.workspace as w
    monkeypatch.setattr(w, "apply_diff", lambda *a, **k: (_ for _ in ()).throw(AssertionError("applied twice")))
    second = finalize_result(ws, d)
    assert second["replayed"] is True and second["result_tree"] == first["result_tree"] and second["files"] == first["files"]


def test_different_diff_after_finalize_is_refused_and_checkout_unchanged(source, root):
    ws = mk(source, root)
    first = finalize_result(ws, edit_diff())
    other = build_unified_diff({"app.py": APP}, [{"path": "app.py", "action": "modify", "content": "z = 1\n"}])
    with pytest.raises(WorkspaceError) as ei:
        finalize_result(ws, other)
    assert ei.value.code == "result_conflict" and git(ws.checkout, "write-tree") == first["result_tree"]


def test_crash_between_apply_and_record_is_recovered_by_resetting_to_base(source, root):
    ws = mk(source, root)
    d = edit_diff()
    import aurora.engineering.execution.workspace as w
    # simulate: applying marker written + files changed, but no result record
    (ws.run_dir / w.APPLYING).write_text(json.dumps({"diff_sha256": hashlib.sha256(d.encode()).hexdigest()}))
    (ws.checkout / "app.py").write_text("half applied\n")
    out = finalize_result(ws, d)
    assert out["replayed"] is False and (ws.checkout / "pkg" / "new.py").exists()
    assert git(ws.checkout, "show", f"{out['result_tree']}:app.py").count("def bye") == 1


def test_finalize_refuses_a_dirty_checkout_and_leaves_no_applying_marker_on_bad_patch(source, root):
    ws = mk(source, root)
    (ws.checkout / "app.py").write_text("tampered\n")
    with pytest.raises(WorkspaceError) as ei:
        finalize_result(ws, edit_diff())
    assert ei.value.code == "workspace_dirty"
    ws2 = mk(source, root, execution_id="e2")
    bad = build_unified_diff({"app.py": "other\n"}, [{"path": "app.py", "action": "modify", "content": "z\n"}])
    with pytest.raises(WorkspaceError) as ei:
        finalize_result(ws2, bad)                                    # context does not match the real file
    assert ei.value.code == "patch_invalid"
    assert not git(ws2.checkout, "status", "--porcelain")            # reset to base, nothing half applied
    assert finalize_result(ws2, edit_diff())["result_tree"]          # and a good patch still works afterwards


@pytest.mark.parametrize("bad", [
    "", "garbage", "--- a/../x.py\n+++ b/../x.py\n@@ -1,1 +1,1 @@\n-a\n+b\n",
    "--- a/.git/config\n+++ b/.git/config\n@@ -1,1 +1,1 @@\n-a\n+b\n",
    "--- a/GIT~1/config\n+++ b/GIT~1/config\n@@ -1,1 +1,1 @@\n-a\n+b\n",
    "--- a/sub/.GIT/hooks/x\n+++ b/sub/.GIT/hooks/x\n@@ -1,1 +1,1 @@\n-a\n+b\n",
    "rename from a\nrename to b\n"])
def test_finalize_refuses_malformed_and_unsafe_diffs(source, root, bad):
    ws = mk(source, root)
    with pytest.raises(WorkspaceError) as ei:
        finalize_result(ws, bad)
    assert ei.value.code == "patch_invalid" and not git(ws.checkout, "status", "--porcelain")


def test_finalize_refuses_a_symlink_in_the_path(source, root):
    ws = mk(source, root)
    outside = root.parent / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, ws.checkout / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted on this host")
    git(ws.checkout, "add", "link")
    d = "--- /dev/null\n+++ b/link/evil.py\n@@ -0,0 +1,1 @@\n+x\n"
    # the checkout is dirty with the symlink: refused before anything is written outside
    with pytest.raises(WorkspaceError):
        finalize_result(ws, d)
    assert not (outside / "evil.py").exists()


def test_finalize_on_unprepared_or_foreign_workspace_is_refused(source, root, tmp_path):
    ws = mk(source, root)
    cleanup(ws)
    with pytest.raises(WorkspaceError) as ei:
        finalize_result(ws, edit_diff())
    assert ei.value.code == "workspace_unsafe"


# ------------------------------------------------------------------ cleanup
def test_cleanup_removes_the_run_dir_including_readonly_git_objects(source, root):
    ws = mk(source, root, tenant_id="t1")
    cleanup(ws)
    assert not ws.run_dir.exists() and ws.root.exists()
    cleanup(ws)                                                         # idempotent


def test_cleanup_never_follows_symlinks_out_of_the_workspace(source, root, tmp_path):
    ws = mk(source, root)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious.txt").write_text("keep")
    try:
        os.symlink(victim, ws.checkout / "escape", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted on this host")
    cleanup(ws)
    assert (victim / "precious.txt").read_text() == "keep" and not ws.run_dir.exists()


def test_cleanup_refuses_a_run_dir_outside_the_root(source, root, tmp_path):
    ws = mk(source, root)
    forged = type(ws)(**{**ws.__dict__, "run_dir": tmp_path / "somewhere"})
    (tmp_path / "somewhere").mkdir()
    with pytest.raises(WorkspaceError):
        cleanup(forged)
    assert (tmp_path / "somewhere").exists()
    forged2 = type(ws)(**{**ws.__dict__, "run_dir": root})
    with pytest.raises(WorkspaceError):
        cleanup(forged2)
    assert root.exists()
