"""Git change detection (explanation + new-test discovery only; validity itself is content based).

Modes: worktree (HEAD vs working tree incl. untracked), staged (index vs HEAD), base (merge-base(ref, HEAD)
vs working tree incl. untracked).  An invalid ref is an error: the engine never guesses a baseline.
"""
from __future__ import annotations

import subprocess
from pathlib import Path


class GitError(Exception):
    pass


def git(root: Path, *args, check=True) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise GitError(f"git unavailable: {e}") from e
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args[:3])} failed: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout.decode("utf-8", "replace")


def repo_identity(root: Path) -> str:
    out = git(root, "rev-list", "--max-parents=0", "HEAD").split()
    if not out:
        raise GitError("repository has no commits; cannot establish repo identity")
    return sorted(out)[0]


def head_sha(root: Path) -> str:
    return git(root, "rev-parse", "HEAD").strip()


def worktree_dirty(root: Path) -> bool:
    return bool(git(root, "status", "--porcelain", "--untracked-files=no").strip())


def resolve_ref(root: Path, ref: str) -> str:
    out = git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).strip()
    if not out:
        raise GitError(f"invalid git ref {ref!r}: set a valid baseline (e.g. `baseline set <ref>`)")
    return out


def _parse(raw: str) -> list:
    toks, out, i = raw.split("\0"), [], 0
    while i < len(toks) and toks[i]:
        st = toks[i]
        if st[0] in "RC":
            out.append({"status": st[0], "old": toks[i + 1], "path": toks[i + 2]}); i += 3
        else:
            out.append({"status": st[0], "old": None, "path": toks[i + 1]}); i += 2
    return out


def changed_files(root: Path, mode: str = "worktree", base: str | None = None) -> list:
    """List of {status: A|M|D|R|C|T|U, path, old} sorted by path.  Deleted files keep their old path."""
    if mode == "staged":
        ch = _parse(git(root, "diff", "--cached", "--name-status", "-z", "-M"))
    else:
        ref = "HEAD"
        if mode == "base":
            ref = git(root, "merge-base", resolve_ref(root, base), "HEAD").strip()
        ch = _parse(git(root, "diff", "--name-status", "-z", "-M", ref))
        seen = {c["path"] for c in ch}
        for p in git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
            if p and p not in seen:
                ch.append({"status": "A", "old": None, "path": p})
    return sorted(ch, key=lambda c: c["path"])


def touched_paths(changes) -> set:
    """Every path whose content may have changed (new path, plus old path for renames/deletes)."""
    out = set()
    for c in changes:
        out.add(c["path"])
        if c["old"]:
            out.add(c["old"])
    return out
