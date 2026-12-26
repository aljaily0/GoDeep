"""Regression tests for the independent-review findings (H1, M1, M2, M3, L2, L3).  Each fails on the pre-fix code."""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

import aurora_tests
from conftest import FILES, add_record, classes, do_plan, git, state_of, tools, write
from evidence import runner, schema
from evidence.deps_python import PyGraph
from evidence.deps_ts import TsGraph
from evidence.fingerprint import Hasher
from evidence.store import Store

A, B = "py:tests/test_a.py", "py:tests/test_b.py"
REAL_TS = Path(__file__).resolve().parents[3] / "frontend" / "node_modules" / "typescript" / "lib" / "typescript.js"


def deps_of(tmp_path, src):
    write(tmp_path, "src/lib.py", "X = 1\n")
    write(tmp_path, "tests/test_t.py", src)
    return PyGraph(tmp_path, ["src"]).closure(["tests/test_t.py"])


# ---- H1 ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("src", [
    "from importlib import import_module as im\nim('lib')\n",
    "import importlib as il\nil.import_module('lib')\n",
    "from importlib import import_module\nimport_module('lib')\n",
    "__import__('lib')\n",
])
def test_h1_literal_loader_resolves_even_through_alias(tmp_path, src):
    files, why = deps_of(tmp_path, src)
    assert "src/lib.py" in files and not why


@pytest.mark.parametrize("src", [
    "from importlib import import_module as im\nn = 'lib'\nim(n)\n",
    "from importlib import import_module as im\nf = im\nf('lib')\n",
    "import importlib\nm = importlib.import_module\nm('lib')\n",
    "import importlib\nimportlib.reload(importlib)\n",
    "exec('import lib')\n",
    "eval('1')\n",
    "code = compile('1', 'x', 'eval')\n",
    "import runpy\nrunpy.run_path('x.py')\n",
    "import importlib.util\nimportlib.util.find_spec('lib')\n",
    "from importlib import util as u\nu.spec_from_file_location('a', 'b')\n",
    "g = getattr\nimport builtins\ngetattr(builtins, '__import__')('lib')\n",
    "import importlib\ngetattr(importlib, 'import_module')('lib')\n",
])
def test_h1_other_dynamic_loading_is_uncertain(tmp_path, src):
    _, why = deps_of(tmp_path, src)
    assert why


def test_h1_alias_no_false_reuse(repo):
    write(repo, "tests/test_a.py", "from importlib import import_module as im\n\ndef test_a():\n    assert im('lib').f() == 1\n")
    add_record(repo, A)
    assert state_of(repo, A)["state"] == "VALID"
    write(repo, "src/lib.py", "import base\n\ndef f():\n    return base.X + 0  # changed\n")
    assert state_of(repo, A)["state"] == "INVALIDATED"  # pre-fix: alias invisible -> stayed VALID


# ---- M1 ---------------------------------------------------------------------------------------------
def test_m1_init_py_appearance_and_removal_invalidate(repo):
    add_record(repo, A)
    assert state_of(repo, A)["state"] == "VALID"
    write(repo, "tests/__init__.py", "")
    ev = state_of(repo, A)
    assert ev["state"] == "INVALIDATED" and any("tests/__init__.py" in r["detail"] for r in ev["reasons"])
    add_record(repo, A)
    assert state_of(repo, A)["state"] == "VALID"
    (repo / "tests" / "__init__.py").unlink()
    assert state_of(repo, A)["state"] == "INVALIDATED"


def test_m1_parent_package_marker_in_chain(repo):
    write(repo, "tests/__init__.py", "")
    add_record(repo, A)
    assert state_of(repo, A)["state"] == "VALID"
    write(repo, "__init__.py", "")  # extends the package chain upward
    assert state_of(repo, A)["state"] == "INVALIDATED"


# ---- M2 ---------------------------------------------------------------------------------------------
needs_ts = pytest.mark.skipif(not REAL_TS.is_file() or not shutil.which("node"), reason="repo typescript/node not available")


@needs_ts
def test_m2_dynamic_import_and_literal_mock(tmp_path):
    write(tmp_path, "frontend/tsconfig.json", "{}")
    write(tmp_path, "frontend/app/mocked.ts", "export const m = 1;\n")
    write(tmp_path, "frontend/app/dyn.ts", "export const d = 1;\n")
    write(tmp_path, "frontend/app/a.test.ts",
          "import { vi } from 'vitest';\nvi.mock('./mocked');\nconst n = 'dyn';\nexport async function f(){ return import('./' + n); }\n")
    g = TsGraph(tmp_path, tsmain=REAL_TS)
    files, why = g.closure(["frontend/app/a.test.ts"])
    assert "frontend/app/mocked.ts" in files  # literal vi.mock path is a dependency
    assert any("dynamic import()/require()" in w for w in why)  # non-literal import() is uncertain


@needs_ts
def test_m2_literal_dynamic_import_and_require_are_certain(tmp_path):
    write(tmp_path, "frontend/tsconfig.json", "{}")
    write(tmp_path, "frontend/app/x.ts", "export const x = 1;\n")
    write(tmp_path, "frontend/app/a.test.ts", "export const f = () => import('./x');\nconst r = require('./x');\n")
    files, why = TsGraph(tmp_path, tsmain=REAL_TS).closure(["frontend/app/a.test.ts"])
    assert "frontend/app/x.ts" in files and not why
    write(tmp_path, "frontend/app/b.test.ts", "declare const require: any; const p = 'x'; require(p);\n")
    assert TsGraph(tmp_path, tsmain=REAL_TS).closure(["frontend/app/b.test.ts"])[1]


# ---- M3 ---------------------------------------------------------------------------------------------
def test_m3_cache_key_includes_ctime_and_inode(tmp_path):
    s = Store(tmp_path)
    s.put("f", 1, 2, 3, 4, "sha")
    assert s.get("f", 1, 2, 3, 4) == "sha"
    assert s.get("f", 1, 2, 99, 4) is None and s.get("f", 1, 2, 3, 77) is None
    s.close()


def test_m3_poisoned_cache_is_bypassed_when_uncached(tmp_path):
    write(tmp_path, "f.txt", "aaaa")
    st = (tmp_path / "f.txt").stat()
    s = Store(tmp_path)
    s.put("f.txt", st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino or 0, "0" * 64)  # attacker-poisoned entry
    assert Hasher(tmp_path, s).file("f.txt") == "0" * 64
    assert Hasher(tmp_path, None).file("f.txt") == schema.sha256_bytes(b"aaaa")
    s.close()


def test_m3_run_never_uses_cache_and_plan_says_so(repo, monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(runner, "run_plan", lambda ctx, store, pl, to=None, log=print: seen.update(cache=ctx.use_cache) or {"run_id": "x", "executed": []})
    assert aurora_tests.main(["--root", str(repo), "run", "--all-known"]) == 0
    assert seen["cache"] is False
    capsys.readouterr()
    aurora_tests.main(["--root", str(repo), "plan"])
    assert "Hash cache: IN USE" in capsys.readouterr().out
    aurora_tests.main(["--root", str(repo), "--no-cache", "plan"])
    assert "bypassed" in capsys.readouterr().out


def test_m3_same_size_edit_with_preserved_mtime_detected_without_cache(repo):
    add_record(repo, A)
    p = repo / "src" / "base.py"
    st = p.stat()
    p.write_bytes(b"X = 2\n")  # same size as "X = 1\n"
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert state_of(repo, A, use_cache=False)["state"] == "INVALIDATED"


# ---- L2 ---------------------------------------------------------------------------------------------
def test_l2_key_requires_hmac_on_local_records(repo, monkeypatch):
    add_record(repo, A)  # unsigned local record
    assert state_of(repo, A)["state"] == "VALID"
    monkeypatch.setenv("AURORA_TEST_EVIDENCE_KEY", "k")
    ev = state_of(repo, A)
    assert ev["state"] == "UNKNOWN" and ev["reasons"][0]["kind"] == "unsigned"
    add_record(repo, A)  # signed because the key is set at record time
    assert state_of(repo, A)["state"] == "VALID"
    monkeypatch.setenv("AURORA_TEST_EVIDENCE_KEY", "other")
    assert state_of(repo, A)["reasons"][0]["kind"] == "bad-signature"


# ---- L3 ---------------------------------------------------------------------------------------------
def test_l3_newest_started_at_wins_over_insertion_order(repo):
    add_record(repo, A)  # PASSED, now
    add_record(repo, A, result="FAILED", started="2020-01-01T00:00:00Z", test_source_hash="f" * 64)  # inserted later but old + different inputs
    assert state_of(repo, A)["state"] == "VALID"


def test_l3_failure_with_identical_fingerprints_beats_pass(repo):
    add_record(repo, B, result="FAILED", started="2020-01-01T00:00:00Z")
    add_record(repo, B)  # newer PASS with identical inputs => flaky, must not be reused
    ev = state_of(repo, B)
    assert ev["state"] == "FAILED"
    assert classes(do_plan(repo))[B] == "AFFECTED"


def test_l3_imported_never_shadows_newer_local(repo, monkeypatch):
    monkeypatch.setenv("AURORA_TEST_EVIDENCE_KEY", "k")
    add_record(repo, A)
    later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    add_record(repo, A, result="FAILED", started=later, source="imported:ci", test_source_hash="e" * 64)
    ev = state_of(repo, A)
    assert ev["state"] == "VALID" and ev["record"]["source"] == "local"


def test_l3_unreadable_trusted_row_is_unknown(repo):
    add_record(repo, A)
    m, store, ctx, units = tools(repo)
    store.db.execute("INSERT INTO evidence(test_id,record_hash,record_json,source,informational,created_at) VALUES(?,?,?,?,0,'x')", (A, "h", "{not json", "local"))
    store.db.commit(); store.close()
    ev = state_of(repo, A)
    assert ev["state"] == "UNKNOWN" and ev["reasons"][0]["kind"] == "unreadable"
