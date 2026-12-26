"""Phase 3: read-only repository provider (deterministic, no network, no git binary)."""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from aurora.engineering.repository import LocalDirectoryProvider, RepositoryError

SHA = "a" * 40
SECRET_LINE = 'api_key = "' + "AKIA" + "IOSFODNN7EXAMPLE" + '"'
APP_PY = '''"""app"""
import os


class Service:
    def run(self, x):
        return x + 1


def helper():
    return 1
'''


def make_repo(tmp_path: Path, git: str | None = "ref", name: str = "app") -> tuple[Path, Path]:
    """Returns (root, repo_dir). git: ref | packed | detached | None."""
    root = tmp_path / "root"
    repo = root / "repos" / name
    files = {
        "README.md": "# App\n\nA small app.\n",
        "docs/ARCHITECTURE.md": "# Architecture\n\nLayered.\n",
        "src/app.py": APP_PY,
        "src/util.js": "export function util() {}\nexport const VALUE = 1;\nclass Box {}\n",
        "src/config.py": f"DEBUG = True\n{SECRET_LINE}\n",
        "tests/test_app.py": "def test_ok():\n    assert True\n",
        "requirements.txt": "fastapi>=0.110\nrequests==2.31.0  # http\n-r other.txt\n",
        "package.json": '{"name": "web", "version": "1.0.0", "dependencies": {"react": "^18"}, "scripts": {"build": "tsc"}}',
        "pyproject.toml": '[project]\nname = "app"\nversion = "0.1"\ndependencies = ["pydantic>=2"]\n',
        "Makefile": "all:\n\techo hi\n",
        ".env": "TOKEN=abc\n",
        ".github/workflows/ci.yml": "name: ci\n",
        "node_modules/x/index.js": "x\n",
        "bin.dat": "ab\x00cd",
    }
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content.encode())
    if git:
        g = repo / ".git"
        (g / "refs" / "heads").mkdir(parents=True, exist_ok=True)
        if git == "ref":
            (g / "HEAD").write_text("ref: refs/heads/main\n")
            (g / "refs" / "heads" / "main").write_text(SHA + "\n")
        elif git == "packed":
            (g / "HEAD").write_text("ref: refs/heads/main\n")
            (g / "packed-refs").write_text(f"# pack-refs\n{SHA} refs/heads/main\n")
        else:
            (g / "HEAD").write_text(SHA + "\n")
    return root, repo


def _link(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this host (Windows needs Developer Mode/admin)")


@pytest.fixture
def prov(tmp_path):
    root, _ = make_repo(tmp_path)
    return LocalDirectoryProvider(root, "repos/app", name="app")


def test_describe_never_exposes_absolute_path(prov, tmp_path):
    d = prov.describe()
    assert d == {"provider": "local", "name": "app"} and str(tmp_path) not in str(d)


def test_read_and_list_basic(prov):
    fc = prov.read_text("src/app.py")
    assert "class Service" in fc.text and fc.sha256 == hashlib.sha256(APP_PY.encode()).hexdigest()
    names = {e.path for e in prov.list_dir("")}
    assert {"README.md", "src", "tests", "docs"} <= names
    assert not names & {".git", ".env", ".github", "node_modules"}            # excluded/protected never listed
    assert all(not e.path.startswith(("node_modules", ".github")) and e.path != ".env" for e in prov.walk())


@pytest.mark.parametrize("bad", ["../x", "/etc/passwd", "C:/Windows/win.ini", "a\\b", "src/../../x", "src//app.py",
                                 "src/./app.py", "x\x00y", "", "~/x", "src/app.py:stream"])
def test_path_traversal_and_lexical_attacks_rejected(prov, bad):
    with pytest.raises(RepositoryError) as ei:
        prov.read_text(bad)
    assert ei.value.code == "path_invalid"


@pytest.mark.parametrize("rel,code", [(".env", "path_protected"), (".github/workflows/ci.yml", "path_protected"),
                                      (".git/HEAD", "path_excluded"), ("node_modules/x/index.js", "path_excluded"),
                                      ("bin.dat", "binary_file"), ("src", "not_a_file"), ("nope.txt", "path_invalid")])
def test_denied_paths(prov, rel, code):
    with pytest.raises(RepositoryError) as ei:
        prov.read_text(rel)
    assert ei.value.code == code


def test_too_large_and_dir_errors(prov):
    with pytest.raises(RepositoryError) as ei:
        prov.read_text("src/app.py", max_bytes=10)
    assert ei.value.code == "file_too_large"
    with pytest.raises(RepositoryError) as ei:
        prov.list_dir("README.md")
    assert ei.value.code == "not_a_directory"


def test_walk_limit(prov):
    with pytest.raises(RepositoryError) as ei:
        prov.walk(max_files=2)
    assert ei.value.code == "limit_exceeded"


def test_symlink_file_refused(tmp_path):
    root, repo = make_repo(tmp_path)
    secret = tmp_path / "outside.txt"
    secret.write_text("TOP SECRET")
    _link(secret, repo / "src" / "leak.txt")
    p = LocalDirectoryProvider(root, "repos/app")
    with pytest.raises(RepositoryError) as ei:
        p.read_text("src/leak.txt")
    assert ei.value.code == "symlink_refused"
    assert "src/leak.txt" not in {e.path for e in p.walk()}


def test_symlink_directory_component_refused(tmp_path):
    root, repo = make_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.txt").write_text("secret")
    _link(outside, repo / "linked")
    p = LocalDirectoryProvider(root, "repos/app")
    for call in (lambda: p.read_text("linked/a.txt"), lambda: p.list_dir("linked")):
        with pytest.raises(RepositoryError) as ei:
            call()
        assert ei.value.code == "symlink_refused"


def test_repo_registered_through_symlink_refused(tmp_path):
    root, repo = make_repo(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _link(outside, root / "repos" / "evil")
    with pytest.raises(RepositoryError) as ei:
        LocalDirectoryProvider(root, "repos/evil")
    assert ei.value.code == "symlink_refused"


@pytest.mark.skipif(os.name != "nt", reason="junctions exist only on Windows")
def test_junction_refused(tmp_path):
    root, repo = make_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.txt").write_text("secret")
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(repo / "junc"), str(outside)], capture_output=True)
    if r.returncode != 0:
        pytest.skip("cannot create a junction on this host")
    p = LocalDirectoryProvider(root, "repos/app")
    with pytest.raises(RepositoryError) as ei:
        p.read_text("junc/a.txt")
    assert ei.value.code == "symlink_refused"


@pytest.mark.parametrize("rel,code", [("../repos/app", "path_invalid"), ("repos/missing", "repo_not_found"),
                                      ("/abs", "path_invalid"), ("repos/app/README.md", "not_a_directory")])
def test_registration_errors(tmp_path, rel, code):
    root, _ = make_repo(tmp_path)
    with pytest.raises(RepositoryError) as ei:
        LocalDirectoryProvider(root, rel)
    assert ei.value.code == code


def test_root_invalid(tmp_path):
    with pytest.raises(RepositoryError) as ei:
        LocalDirectoryProvider(tmp_path / "nope", "x")
    assert ei.value.code == "repo_root_invalid"


@pytest.mark.parametrize("mode", ["ref", "packed", "detached"])
def test_revision_from_git_files(tmp_path, mode):
    root, _ = make_repo(tmp_path, git=mode)
    rev = LocalDirectoryProvider(root, "repos/app").revision()
    assert rev.commit == SHA and rev.source == "git_head" and rev.content_hash
    assert rev.ref == (None if mode == "detached" else "refs/heads/main") and rev.label == SHA


def test_revision_without_git_uses_content_hash_and_changes(tmp_path):
    root, repo = make_repo(tmp_path, git=None)
    p = LocalDirectoryProvider(root, "repos/app")
    r1 = p.revision()
    assert r1.source == "content_hash" and r1.commit is None and r1.label == f"content:{r1.content_hash}"
    (repo / "README.md").write_text("changed")
    assert p.revision().content_hash != r1.content_hash


def test_bad_git_head_is_ignored(tmp_path):
    root, repo = make_repo(tmp_path, git="ref")
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/../../etc\n")
    assert LocalDirectoryProvider(root, "repos/app").revision().commit is None


def test_short_name_alias_and_hardlink_are_refused(tmp_path):
    """QA M4 / L1: an 8.3 alias (ENV~1 -> .env) and a hard link to a file outside the repository are never read."""
    root, repo = make_repo(tmp_path)
    (repo / ".env").write_text("S=1\n")
    (root / "outside.txt").write_text("OUTSIDE\n")
    try:
        os.link(root / "outside.txt", repo / "hard.txt")
    except OSError as exc:                                   # pragma: no cover - filesystem without hard links
        pytest.skip(f"hard links not supported here: {exc}")
    p = LocalDirectoryProvider(root, "repos/app")
    for alias in ("ENV~1", "src/APP~1.PY", "docs/ARCHIT~1.MD"):
        with pytest.raises(RepositoryError) as e:
            p.read_text(alias)
        assert e.value.code == "path_invalid"
    with pytest.raises(RepositoryError) as e:
        p.read_text("hard.txt")
    assert e.value.code == "hardlink_refused"
    assert p.revision().content_hash is not None             # a hard link does not break the content identity
