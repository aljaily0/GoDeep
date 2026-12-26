"""Shared helpers: synthetic git repos in tmp_path (the real AURORA suites are never run here)."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evidence import changes, manifest as mf, planner, runner  # noqa: E402
from evidence.store import open_store  # noqa: E402
from evidence.validator import Context  # noqa: E402

MANIFEST = '''
[settings]
max_age_days = 30
[profiles.py]
kind = "pytest"
cwd = "."
test_globs = ["tests/test_*.py"]
python_roots = ["src"]
argv = ["{python}", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "junit_family=xunit1", "--junitxml={junit}", "{files}"]
env = { PYTHONPATH = "src" }
config_files = ["pytest.ini"]
dependency_files = ["requirements.txt"]
[[security_scopes]]
name = "sec"
globs = ["src/secure.py"]
tests = ["tests/test_sec.py"]
'''
FILES = {
    ".gitignore": ".aurora-test-data/\n__pycache__/\n",
    ".aurora/testing/manifest.toml": MANIFEST,
    "pytest.ini": "[pytest]\n",
    "requirements.txt": "pytest\n",
    "docs/readme.md": "docs\n",
    "src/base.py": "X = 1\n",
    "src/lib.py": "import base\n\ndef f():\n    return base.X\n",
    "src/other.py": "def g():\n    return 2\n",
    "src/secure.py": "def s():\n    return True\n",
    "tests/test_a.py": "from lib import f\n\ndef test_a():\n    assert f() == 1\n",
    "tests/test_b.py": "from other import g\n\ndef test_b():\n    assert g() == 2\n",
    "tests/test_sec.py": "from secure import s\n\ndef test_sec():\n    assert s()\n",
}


def git(root, *a):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *a], cwd=root, check=True, capture_output=True)


def write(root, rel, text):
    p = Path(root, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode())


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    for rel, text in FILES.items():
        write(root, rel, text)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return root


def tools(root):
    m = mf.load(root)
    store = open_store(root)
    return m, store, Context(root, m, store), mf.discover(root, m)


def do_plan(root, all_known=True, mode="worktree"):
    m, store, ctx, units = tools(root)
    pl = planner.plan(ctx, store, units, changes.changed_files(root, mode), all_known)
    store.close()
    return pl


def do_run(root, all_known=True):
    m, store, ctx, units = tools(root)
    pl = planner.plan(ctx, store, units, changes.changed_files(root), all_known)
    res = runner.run_plan(ctx, store, pl, log=lambda s: None)
    store.close()
    return pl, res


def classes(pl):
    return {u["id"]: u["classification"] for u in pl["units"]}


def clone_tree(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".aurora-test-data", "__pycache__"))
    return dst


def add_record(root, uid, result="PASSED", started=None, source="local", sign=True, **over):
    """Insert a synthetic evidence record built from the CURRENT fingerprints (no test execution)."""
    import time
    m, store, ctx, units = tools(root)
    u = next(x for x in units if x["id"] == uid)
    r = {"passed": int(result == "PASSED"), "failed": int(result == "FAILED"), "skipped": 0, "errors": 0}
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    rec = runner.make_record(ctx, u, ctx.fingerprint(u), result, r, 5, "" if result == "PASSED" else "assertion", "", now, "abc", False, "r1")
    rec.update(over, source=source, **({"started_at": started} if started else {}))
    from evidence import schema
    rec.pop("hmac", None)
    rec["record_hash"] = schema.record_hash(rec)
    if ctx.key and sign:
        rec["hmac"] = schema.sign(ctx.key, rec["record_hash"])
    store.add_record(rec)
    store.close()
    return rec


def state_of(root, uid, use_cache=True):
    from evidence.validator import evaluate
    m, store, ctx, units = tools(root)
    ctx = Context(root, m, store, use_cache=use_cache)
    ev = evaluate(ctx, next(x for x in units if x["id"] == uid), store.records_for(uid))
    store.close()
    return ev
