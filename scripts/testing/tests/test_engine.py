import json
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import classes, clone_tree, do_plan, do_run, git, tools, write
from evidence import changes, fingerprint, manifest as mf, planner, runner, schema, transfer
from evidence.store import CorruptStore, open_store
from evidence.validator import Context, evaluate

A, B, S = "py:tests/test_a.py", "py:tests/test_b.py", "py:tests/test_sec.py"
CLI = Path(__file__).resolve().parents[1] / "aurora_tests.py"


@pytest.fixture(scope="module")
def ran_template(tmp_path_factory):
    """Run the 3 synthetic tests for real once per module; each test gets a cheap copy (repo + evidence store)."""
    from conftest import FILES, git as g
    root = tmp_path_factory.mktemp("tpl") / "repo"
    root.mkdir()
    g(root, "init", "-q"); g(root, "config", "core.autocrlf", "false")
    for rel, text in FILES.items():
        write(root, rel, text)
    g(root, "add", "-A"); g(root, "commit", "-qm", "init")
    pl, res = do_run(root)
    return root, pl, res


@pytest.fixture
def ran(ran_template, tmp_path):
    import shutil
    root, pl, res = ran_template
    dst = tmp_path / "repo"
    shutil.copytree(root, dst, ignore=shutil.ignore_patterns("__pycache__"))
    return dst, pl, res


def test_sha256_over_bytes_crlf_differs(tmp_path):
    assert schema.sha256_bytes(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    write(tmp_path, "a.txt", "x\ny\n")
    write(tmp_path, "b.txt", "x\r\ny\r\n")
    h = fingerprint.Hasher(tmp_path)
    assert h.file("a.txt") != h.file("b.txt") and h.file("nope") is None


def test_record_creation_and_schema(ran):
    repo, pl, res = ran
    assert {e["result"] for e in res["executed"]} == {"PASSED"} and len(res["executed"]) == 3
    m, store, ctx, units = tools(repo)
    rec = store.records_for(A)[0][1]
    assert schema.validate(rec) == [] and rec["state"] == "VALID" and rec["counts"]["passed"] == 1
    assert "src/lib.py" in rec["deps"] and "src/base.py" in rec["deps"]  # transitive
    bad = dict(rec); del bad["deps"]
    assert schema.validate(bad)
    assert schema.validate(dict(rec, test_path="../x"))
    assert schema.validate(dict(rec, result="MAYBE"))


def test_persistence_across_processes(ran):
    repo, _, _ = ran
    out = subprocess.run([sys.executable, str(CLI), "--root", str(repo), "status", "--json"], capture_output=True, text=True, check=True).stdout
    assert json.loads(out)["counts"] == {"VALID": 3}


def test_valid_reuse_executes_nothing(ran, monkeypatch):
    repo, _, _ = ran
    calls = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: (calls.append(argv), real(argv, *a, **k))[1])
    real_popen = subprocess.Popen  # the engine spawns tests via Popen (enforced deadline): watch it too
    monkeypatch.setattr(subprocess, "Popen", lambda argv, *a, **k: (calls.append(argv), real_popen(argv, *a, **k))[1])
    pl, res = do_run(repo)
    assert set(classes(pl).values()) == {"REUSED"} and res["executed"] == []
    assert not any("pytest" in " ".join(map(str, c)) for c in calls)


def test_dry_run_spawns_no_pytest(repo, monkeypatch, capsys):
    from aurora_tests import main
    calls = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: (calls.append(argv), real(argv, *a, **k))[1])
    real_popen = subprocess.Popen  # the engine spawns tests via Popen (enforced deadline): watch it too
    monkeypatch.setattr(subprocess, "Popen", lambda argv, *a, **k: (calls.append(argv), real_popen(argv, *a, **k))[1])
    assert main(["--root", str(repo), "plan", "--all-known"]) == 0
    assert calls and not any("pytest" in " ".join(map(str, c)) for c in calls)
    assert "NEW=3" in capsys.readouterr().out


def test_dependency_change_invalidates_only_dependent(ran):
    repo, _, _ = ran
    write(repo, "src/base.py", "X = 1  # changed\n")
    pl = do_plan(repo)
    c = classes(pl)
    assert c[A] == "AFFECTED" and c[B] == "REUSED" and c[S] == "REUSED"
    u = next(x for x in pl["units"] if x["id"] == A)
    assert "dependency changed: src/base.py" in u["explanation"] and u["selected"] and u["state"] == "INVALIDATED"
    assert next(x for x in pl["units"] if x["id"] == B)["selected"] is False


def test_default_scope_only_touches_related(ran):
    repo, _, _ = ran
    write(repo, "src/base.py", "X = 1  # changed\n")
    pl = do_plan(repo, all_known=False)
    assert [u["id"] for u in pl["units"] if u["selected"]] == [A]


def test_test_file_change_invalidates(ran):
    repo, _, _ = ran
    write(repo, "tests/test_b.py", "from other import g\n\ndef test_b():\n    assert g() == 2  # edit\n")
    pl = do_plan(repo)
    assert classes(pl)[B] == "AFFECTED" and "test file changed" in next(u for u in pl["units"] if u["id"] == B)["explanation"]
    assert classes(pl)[A] == "REUSED"


def test_config_mismatch(ran):
    repo, _, _ = ran
    write(repo, "pytest.ini", "[pytest]\naddopts = -q\n")
    pl = do_plan(repo)
    assert set(classes(pl).values()) == {"AFFECTED"} and "config file changed: pytest.ini" in pl["units"][0]["explanation"]
    write(repo, "pytest.ini", "[pytest]\n")
    write(repo, "requirements.txt", "pytest\nfoo\n")
    assert set(classes(do_plan(repo)).values()) == {"AFFECTED"}


def test_environment_mismatch(ran, monkeypatch):
    repo, _, _ = ran
    real = fingerprint.installed_distributions
    monkeypatch.setattr(fingerprint, "installed_distributions", lambda: {**real(), "pytest": "0.0.1"})
    pl = do_plan(repo)
    assert set(classes(pl).values()) == {"AFFECTED"} and "installed packages changed: pytest" in pl["units"][0]["explanation"]


def test_docs_only_and_commit_without_content_change_keep_evidence(ran):
    repo, _, _ = ran
    write(repo, "docs/readme.md", "new docs\n")
    pl = do_plan(repo, all_known=False)
    assert pl["selected_count"] == 0 and set(classes(pl).values()) == {"REUSED"}
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "docs")
    git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
    assert set(classes(do_plan(repo)).values()) == {"REUSED"}


def test_new_test_discovery_and_rename_delete(ran):
    repo, _, _ = ran
    write(repo, "tests/test_c.py", "def test_c():\n    assert True\n")
    pl = do_plan(repo, all_known=False)
    assert classes(pl)["py:tests/test_c.py"] == "NEW" and [u["id"] for u in pl["units"] if u["selected"]] == ["py:tests/test_c.py"]
    git(repo, "add", "-A"); git(repo, "mv", "tests/test_a.py", "tests/test_a2.py")
    pl = do_plan(repo)
    c = classes(pl)
    assert c["py:tests/test_a2.py"] == "NEW" and A not in c and [o["id"] for o in pl["orphans"]] == [A]
    assert any("renamed from tests/test_a.py" in u["explanation"] for u in pl["units"])
    (repo / "src" / "other.py").unlink()  # deleted dependency
    pl = do_plan(repo)
    u = next(x for x in pl["units"] if x["id"] == B)
    assert u["classification"] == "AFFECTED" and "dependency deleted: src/other.py" in u["explanation"] and u["selected"]


def test_new_import_added_invalidates(ran):
    repo, _, _ = ran
    write(repo, "src/other.py", "import base\n\ndef g():\n    return 2\n")
    pl = do_plan(repo)
    u = next(x for x in pl["units"] if x["id"] == B)
    assert u["classification"] == "AFFECTED" and "src/base.py" in u["explanation"]
    # the unchanged-by-content new import means test_a (not importing other) stays reusable
    assert classes(pl)[A] == "REUSED"


def test_security_regression_selection(ran):
    repo, _, _ = ran
    write(repo, "src/secure.py", "def s():\n    return 1\n")
    pl = do_plan(repo, all_known=False)
    u = next(x for x in pl["units"] if x["id"] == S)
    assert u["classification"] == "REQUIRED_REGRESSION" and u["selected"] and u["security_scopes_triggered"] == ["sec"]
    assert "security scope 'sec'" in u["explanation"]
    assert [x["id"] for x in pl["units"] if x["selected"]] == [S]


def test_always_rerun_scope_forces_even_if_valid(ran):
    repo, _, _ = ran
    m, store, ctx, units = tools(repo)
    m["security_scopes"][0]["always_rerun_on_change"] = True
    pl = planner.plan(ctx, store, units, [{"status": "M", "path": "src/secure.py", "old": None}], False)
    assert classes(pl)[S] == "REQUIRED_REGRESSION"


def test_failing_test_recorded_with_classification(repo):
    write(repo, "tests/test_fail.py", "def test_x():\n    assert 1 == 2\n")
    pl, res = do_run(repo)
    f = next(e for e in res["executed"] if e["id"] == "py:tests/test_fail.py")
    assert f["result"] == "FAILED" and f["failure_class"] == "assertion" and f["counts"]["failed"] == 1
    m, store, ctx, units = tools(repo)
    ev = evaluate(ctx, next(u for u in units if u["id"] == f["id"]), store.records_for(f["id"]))
    assert ev["state"] == "FAILED"
    assert classes(do_plan(repo))["py:tests/test_fail.py"] == "AFFECTED"
    # collection/import error is an ERROR, not an assertion
    write(repo, "tests/test_err.py", "import does_not_exist_xyz\n\ndef test_y():\n    pass\n")
    _, res = do_run(repo)
    e = next(x for x in res["executed"] if x["id"] == "py:tests/test_err.py")
    assert e["result"] == "ERROR" and e["failure_class"] == "error"


def test_redaction_and_bounded_summary():
    t = runner.redact("postgresql://user:hunter2@host/db password=abc123 " + "A" * 10000)
    assert "hunter2" not in t and "abc123" not in t and len(t) <= runner.MAX_SUMMARY


def test_dynamic_import_is_uncertain(ran):
    repo, _, _ = ran
    write(repo, "tests/test_dyn.py", "import importlib\n\ndef test_d():\n    importlib.import_module(\"o\" + \"ther\")\n")
    m, store, ctx, units = tools(repo)
    fp = ctx.fingerprint(next(u for u in units if u["path"].endswith("test_dyn.py")))
    assert fp["deps_uncertain"]


def test_store_corruption_never_passes(ran):
    repo, _, _ = ran
    (repo / ".aurora-test-data" / "evidence.sqlite3").write_bytes(b"this is not a database" * 100)
    m, store, ctx, units = tools(repo)
    assert isinstance(store, CorruptStore)
    pl = planner.plan(ctx, store, units, [], True)
    assert set(classes(pl).values()) == {"AFFECTED"} and all(u["state"] == "UNKNOWN" for u in pl["units"]) and pl["warnings"]
    s2 = open_store(repo, rebuild=True)
    assert not s2.corrupt and list((repo / ".aurora-test-data").glob("evidence.sqlite3.corrupt-*"))
    s2.close()


def test_tampered_record_is_unknown(ran):
    repo, _, _ = ran
    m, store, ctx, units = tools(repo)
    rec = store.records_for(A)[0][1]
    rec["duration_ms"] = 12345  # content edit without re-hash
    store.db.execute("UPDATE evidence SET record_json=? WHERE test_id=?", (json.dumps(rec), A)); store.db.commit()
    ev = evaluate(ctx, next(u for u in units if u["id"] == A), store.records_for(A))
    assert ev["state"] == "UNKNOWN" and ev["reasons"][0]["kind"] == "tampered"


def test_expiry(ran):
    repo, _, _ = ran
    m, store, ctx, units = tools(repo)
    ev = evaluate(ctx, units[0], store.records_for(units[0]["id"]), now=__import__("time").time() + 40 * 86400)
    assert ev["state"] == "EXPIRED"


def test_forget_supersedes(ran):
    repo, _, _ = ran
    m, store, ctx, units = tools(repo)
    assert store.supersede(A) == 1 and store.records_for(A) == []


# ---- imported evidence ----------------------------------------------------------------------------------
def _sign_store(repo, key):
    m, store, ctx, units = tools(repo)
    for tid in store.test_ids():
        rec = store.records_for(tid)[0][1]
        rec["hmac"] = schema.sign(key, rec["record_hash"])
        store.db.execute("UPDATE evidence SET record_json=? WHERE test_id=?", (json.dumps(rec), tid))
    store.db.commit(); store.close()


@pytest.fixture
def bundle(ran, tmp_path, monkeypatch):
    repo, _, _ = ran
    monkeypatch.setenv("AURORA_TEST_EVIDENCE_KEY", "k1")
    _sign_store(repo, "k1")  # with a key configured, local records must carry an HMAC too (L2)
    m, store, ctx, units = tools(repo)
    dest = tmp_path / "b.json"
    assert transfer.export_bundle(ctx, store, units, str(dest))["exported"] == 3
    other = clone_tree(repo, tmp_path / "clone")
    return other, dest


def _import(other, dest):
    m, store, ctx, units = tools(other)
    res = transfer.import_bundle(ctx, store, str(dest), "ci")
    states = {u["id"]: evaluate(ctx, u, store.records_for(u["id"]))["state"] for u in units}
    store.close()
    return res, states


def test_import_valid_with_key(bundle):
    other, dest = bundle
    res, states = _import(other, dest)
    assert res["imported"] == 3 and not res["rejected"] and set(states.values()) == {"VALID"}  # reuse of shared evidence
    pl = do_plan(other)
    assert set(classes(pl).values()) == {"REUSED"}


def test_import_without_key_is_informational(bundle, monkeypatch):
    other, dest = bundle
    monkeypatch.delenv("AURORA_TEST_EVIDENCE_KEY")
    res, states = _import(other, dest)
    assert res["informational"] == 3 and set(states.values()) == {"UNKNOWN"} and res["note"]


def test_import_wrong_key_bad_hmac_rejected(bundle, monkeypatch):
    other, dest = bundle
    monkeypatch.setenv("AURORA_TEST_EVIDENCE_KEY", "different")
    res, states = _import(other, dest)
    assert len(res["rejected"]) == 3 and res["imported"] == 0 and set(states.values()) == {None}


def _mutate(dest, fn):
    d = json.loads(dest.read_text())
    for r in d["records"]:
        fn(r)
    dest.write_text(json.dumps(d))


def test_import_wrong_repo_identity_rejected(bundle):
    other, dest = bundle
    _mutate(dest, lambda r: r.update(repo_identity="0" * 40))
    res, _ = _import(other, dest)
    assert len(res["rejected"]) == 3 and "identity" in res["rejected"][0]["why"]


def test_import_path_traversal_rejected(bundle):
    other, dest = bundle
    _mutate(dest, lambda r: r["deps"].update({"../../etc/passwd": "0" * 64}))
    res, _ = _import(other, dest)
    assert len(res["rejected"]) == 3 and "unsafe path" in res["rejected"][0]["why"]
    _mutate(dest, lambda r: r.update(test_path="C:/x.py"))
    assert len(_import(other, dest)[0]["rejected"]) == 3


def test_import_tampered_content_rejected(bundle):
    other, dest = bundle
    _mutate(dest, lambda r: r.update(duration_ms=r["duration_ms"] + 987654))
    res, _ = _import(other, dest)
    assert len(res["rejected"]) == 3 and "record_hash" in res["rejected"][0]["why"]


def test_imported_evidence_from_other_environment_invalidated(bundle, monkeypatch):
    other, dest = bundle
    _import(other, dest)
    real = fingerprint.installed_distributions
    monkeypatch.setattr(fingerprint, "installed_distributions", lambda: {**real(), "pytest": "0.0.1"})
    assert set(classes(do_plan(other)).values()) == {"AFFECTED"}


def test_changes_modes_and_invalid_base(repo):
    write(repo, "docs/readme.md", "z\n")
    write(repo, "newfile.txt", "n\n")
    assert {c["path"] for c in changes.changed_files(repo)} == {"docs/readme.md", "newfile.txt"}
    git(repo, "add", "docs/readme.md")
    assert [c["path"] for c in changes.changed_files(repo, "staged")] == ["docs/readme.md"]
    assert {c["path"] for c in changes.changed_files(repo, "base", "HEAD")} == {"docs/readme.md", "newfile.txt"}
    with pytest.raises(changes.GitError):
        changes.changed_files(repo, "base", "no-such-ref")
