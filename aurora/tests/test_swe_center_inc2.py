"""Software Engineering Center increment 2: secret scan, baseline, static analysis, SBOM evidence,
per-level required verifiers, and an opt-in real-Docker sandbox integration test."""
import json
import os
import shutil
import subprocess
import time

import pytest

from aurora.agent_contract import AutonomyLevel
from aurora.execution import DockerSandboxRunner, SandboxResult
from aurora.swe_contract import PatchScope
from aurora.swe_pipeline import SoftwareEngineeringCenter, SWE_TOOL_NAMES
from aurora.swe_scan import (
    diff_findings, redact_output, sbom_delta, scan_added_lines, scan_line, shannon_entropy,
)
from aurora.swe_verifiers import (
    ALL_VERIFIER_IDS, DEFAULT_REQUIRED_L1, DEFAULT_REQUIRED_L2, DockerTestRunner,
    EXTENDED_VERIFIER_IDS, SubprocessTestRunner, V_BASELINE, V_SBOM, V_SECRETS, V_STATIC, V_TESTS,
)
from aurora.swe_workers import PatchReplayWorker
from aurora.trust import Verdict
from test_swe_center import (  # noqa: F401  (fixtures env/repo are shared)
    CALC, CALC_FIXED, GOOD, TEST_CALC, Env, env, mkdiff, repo, verdicts,
)

# Strings are assembled at runtime so this file itself never contains a scannable secret.
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
GH = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3fG5"
SLACK = "xoxb-" + "123456789012-abcdefghijkl"
KEY = "-----BEGIN RSA " + "PRIVATE KEY-----"
RAND = "q8Zr4TkV2mXw9LpB7nYc"


def with_added(line: str, path: str = "calc.py") -> str:
    new = CALC_FIXED + line + "\n"
    return mkdiff("calc.py", CALC, new) if path == "calc.py" else GOOD + mkdiff(path, "", line + "\n")


# ------------------------------------------------------------------ secret scanner (unit)
@pytest.mark.parametrize("line,rule", [
    (KEY, "private_key"), (f"k = '{AWS}'", "aws_access_key_id"), (f"t = '{GH}'", "github_token"),
    (f"s = '{SLACK}'", "slack_token"), ('{"type": "service_account"}', "gcp_service_account"),
    ("g = 'AIza" + "SyA1B2c3D4e5F6g7H8i9J0kLmNoPqRsTuVw'", "gcp_api_key"),
    (f"DB_PASSWORD = '{RAND}'", "high_entropy_assignment"),
    (f"api_token: {RAND}", "high_entropy_assignment"),
])
def test_scanner_detects_high_confidence_secrets(line, rule):
    assert rule in scan_line(line)


@pytest.mark.parametrize("line", [
    "password = 'changeme-please'", "token = os.environ['TOKEN']", "secret = get_secret_value()",
    "PASSWORD = 'aaaaaaaaaaaaaaaa'", "token = 'abc'", "password_field = 'user_password_field'",
    "api_key = '<your api key>'", "x = 1", "# the aws access key looks like AKIA...",
])
def test_scanner_ignores_placeholders_and_code(line):
    assert scan_line(line) == []
    assert shannon_entropy("") == 0.0


def test_scanner_only_looks_at_added_lines_and_never_returns_the_value():
    base = f"TOKEN = '{GH}'\n"
    removal = mkdiff("conf.py", base, "TOKEN = None\n")
    assert scan_added_lines(removal) == []                       # removed line: not a finding
    ctx = mkdiff("conf.py", base + "a = 1\n", base + "a = 2\n")
    assert scan_added_lines(ctx) == []                           # context line: not a finding
    found = scan_added_lines(mkdiff("conf.py", "a = 1\n", f"a = 1\nTOKEN = '{GH}'\n"))
    assert found and found[0]["path"] == "conf.py" and found[0]["line"] == 2
    assert GH not in json.dumps(found) and set(found[0]) == {"path", "line", "rule", "line_length"}


# V6-09: shapes the first scanner missed. Values are assembled at runtime (this file must stay scan-clean).
HEX_LOWER = "a1b2c3d4e5f6" + "0718293a4b5c6d7e8f90"
HEX_LOWER_DIGIT_FIRST = "9f8e7d6c5b4a" + "39281706f5e4d3c2b1a0"
ALPHA_LOWER = "qwertyuiopasdf" + "ghjklzxcvbn"
SPACED = "correct horse " + "battery staple"


@pytest.mark.parametrize("line,rule", [
    (f'secret_key = "{HEX_LOWER}"', "high_entropy_assignment"),               # lowercase hex starting a-f
    (f'secret_key = "{HEX_LOWER_DIGIT_FIRST}"', "high_entropy_assignment"),
    (f'api_key = "{ALPHA_LOWER}"', "high_entropy_assignment"),                # lowercase, no separator
    ('password = "Zx9Qw3Rt7Yp2' + 'Lk5Mn8_sample"', "high_entropy_assignment"),   # placeholder word is a suffix only
    ('password = "' + SPACED + '"', "high_entropy_assignment"),               # passphrase with spaces
    ('DATABASE_URL = "postgresql://u:Zx9Qw3Rt7Yp2' + '@db/x"', "url_credentials"),
    ('amqp://svc:' + 'hQ7vN2xLp9Rt@broker:5672/', "url_credentials"),
    ('k = "sk_live_' + '4eC39HqLyjWDarjtT1zdp7dc"', "prefixed_api_key"),
    ('k = "sk-ant-' + 'api03-Zx9Qw3Rt7Yp2Lk5Mn8Bv4Cd"', "prefixed_api_key"),
    ('Authorization: Bearer ' + 'eyJhbGciOiJIUzI1NiJ9.abc123DEF456ghi', "bearer_credential"),
    ("headers = {'Authorization': 'Bearer " + "Zx9Qw3Rt7Yp2Lk5Mn8Bv4'}", "bearer_credential"),
])
def test_scanner_detects_previously_missed_secret_shapes(line, rule):
    assert rule in scan_line(line)


@pytest.mark.parametrize("line", [
    "password = 'Enter your password here'", 'label = "Password must be at least 12 characters"',
    "password = 'REPLACE_WITH_URL_SAFE_HEX_PASSWORD'", "secret = 'your_api_key_here'",
    "url = 'postgresql://user:password@localhost/db'", "DATABASE_URL=postgresql://user:${DB_PASSWORD}@db/x",
    "headers = {'Authorization': f'Bearer {token}'}", "k = 'sk_live_" + "x" * 24 + "'",
    "token = 'authentication_token_value'", "token = 'internationalization'",
    "password_field = 'user_password_field'", "secret = settings.secret_key_value", "hash = '" + HEX_LOWER + "'",
])
def test_scanner_stays_quiet_on_benign_lines(line):
    assert scan_line(line) == []


# ------------------------------------------------------------------ secret verifier (pipeline)
@pytest.mark.parametrize("secret", [KEY, f"AWS = '{AWS}'", f"t = '{GH}'", f"s = '{SLACK}'",
                                    f"PASSWORD = '{RAND}'"])
def test_patch_adding_a_secret_is_denied_with_redacted_evidence(env, repo, secret):
    res = env.run(repo, PatchReplayWorker(with_added(secret)))
    assert res.status == "denied" and verdicts(res)[V_SECRETS] == Verdict.DENY
    blob = res.bundle.model_dump_json() + res.message + res.decision.model_dump_json()
    for raw in (AWS, GH, SLACK, RAND, "BEGIN RSA"):
        assert raw not in blob


def test_redact_output_hides_secret_lines_from_tracebacks():
    out = redact_output(f"  File x.py, line 3\n    t = '{GH}'\nSyntaxError")
    assert GH not in out and "SyntaxError" in out and "line 3" in out


def test_clean_patch_passes_all_extended_verifiers(env, repo):
    res = env.run(repo, PatchReplayWorker(GOOD))
    assert res.status == "allowed", res.message
    assert {i.verifier_id for i in res.bundle.items} == DEFAULT_REQUIRED_L2
    assert all(i.verdict == Verdict.ALLOW for i in res.bundle.items)


# ------------------------------------------------------------------ baseline
def test_test_that_already_passes_on_base_is_not_a_fix(env, tmp_path):
    repo = tmp_path / "ok_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "calc.py").write_bytes((CALC_FIXED).encode())
    (repo / "tests" / "test_calc.py").write_bytes((TEST_CALC).encode())
    diff = mkdiff("calc.py", CALC_FIXED, CALC_FIXED + "\n\ndef noop():\n    return None\n")
    res = env.run(repo, PatchReplayWorker(diff))
    assert res.status == "denied" and verdicts(res)[V_BASELINE] == Verdict.DENY
    assert "not a fix" in res.message
    assert verdicts(res)[V_TESTS] == Verdict.ALLOW


class FixedRunner(SubprocessTestRunner):
    def __init__(self, rc, timed_out=False):
        self.rc, self.timed_out = rc, timed_out

    def run(self, workdir, argv, timeout_seconds):
        return SandboxResult(self.rc, "", "", self.timed_out)


@pytest.mark.parametrize("rc,timed_out", [(127, False), (125, False), (124, True),
                                          (2, False), (3, False), (4, False), (137, False), (139, False)])
def test_baseline_infrastructure_failure_is_inconclusive_and_denies(tmp_path, repo, rc, timed_out):
    e = Env(tmp_path, runner=FixedRunner(rc, timed_out))
    res = e.run(repo, PatchReplayWorker(GOOD))
    assert res.status == "denied" and verdicts(res)[V_BASELINE] == Verdict.INCONCLUSIVE


def test_baseline_exit_code_1_is_the_only_demonstrated_failure(tmp_path, repo):
    res = Env(tmp_path, runner=FixedRunner(1)).run(repo, PatchReplayWorker(GOOD))
    assert verdicts(res)[V_BASELINE] == Verdict.ALLOW


def test_baseline_with_no_collected_tests_denies(tmp_path, repo):
    res = Env(tmp_path, runner=FixedRunner(5)).run(repo, PatchReplayWorker(GOOD))
    assert verdicts(res)[V_BASELINE] == Verdict.DENY


def test_baseline_runs_before_the_patched_run_on_an_unpatched_tree(env, repo):
    res = env.run(repo, PatchReplayWorker(GOOD))
    assert res.status == "allowed"
    assert len(env.runner.calls) == 2                       # baseline + patched
    base = next(i for i in res.bundle.items if i.verifier_id == V_BASELINE)
    assert base.details["returncode"] != 0


# ------------------------------------------------------------------ static analysis
UNUSED = CALC_FIXED.replace("def add", "import os\n\n\ndef add", 1)


def test_new_ruff_violation_is_denied(env, repo):
    res = env.run(repo, PatchReplayWorker(mkdiff("calc.py", CALC, UNUSED)))
    assert res.status == "denied" and verdicts(res)[V_STATIC] == Verdict.DENY
    item = next(i for i in res.bundle.items if i.verifier_id == V_STATIC)
    assert item.details["new_findings"][0]["code"] == "F401"


def test_preexisting_violations_do_not_count_only_new_ones(tmp_path):
    repo = tmp_path / "r"
    (repo / "tests").mkdir(parents=True)
    legacy = "import os\n" + CALC
    (repo / "calc.py").write_bytes((legacy).encode())
    (repo / "tests" / "test_calc.py").write_bytes((TEST_CALC).encode())
    e = Env(tmp_path)
    ok = e.run(repo, PatchReplayWorker(mkdiff("calc.py", legacy, "import os\n" + CALC_FIXED)))
    assert ok.status == "allowed", ok.message          # the old F401 moved/stayed: not new
    item = next(i for i in ok.bundle.items if i.verifier_id == V_STATIC)
    assert item.details["base_findings"] == 1 == item.details["patched_findings"]
    worse = "import os\nimport sys\n" + CALC_FIXED
    bad = e.run(repo, PatchReplayWorker(mkdiff("calc.py", legacy, worse)))
    assert verdicts(bad)[V_STATIC] == Verdict.DENY


def test_static_rule_set_is_configurable(tmp_path, repo):
    e = Env(tmp_path)
    e.center = SoftwareEngineeringCenter(e.guard, e.gateway, e.box, allow_unisolated_tests=True,
                                         static_select=("E9", "F"), static_ignore=("F401",))
    res = e.run(repo, PatchReplayWorker(mkdiff("calc.py", CALC, UNUSED)))
    assert res.status == "allowed", res.message
    with pytest.raises(ValueError):
        SoftwareEngineeringCenter(e.guard, e.gateway, e.box, required_l2={"swe.nope"})


def test_syntax_error_is_a_new_finding(env, repo):
    res = env.run(repo, PatchReplayWorker(mkdiff("calc.py", CALC, CALC_FIXED + "def (:\n")))
    assert verdicts(res)[V_STATIC] == Verdict.DENY


def test_ruff_unavailable_is_inconclusive_never_allow(env, repo, monkeypatch):
    monkeypatch.setattr("aurora.swe_scan.ruff_available", lambda: False)
    res = env.run(repo, PatchReplayWorker(GOOD))
    assert res.status == "denied" and verdicts(res)[V_STATIC] == Verdict.INCONCLUSIVE
    assert not res.allowed and res.decision.allowed is False


def test_non_python_patch_has_nothing_to_analyse(env, repo):
    (repo / "NOTES.txt").write_bytes(b"a\n")                 # digest is taken by the order below
    res = env.run(repo, PatchReplayWorker(GOOD + mkdiff("NOTES.txt", "a\n", "b\n")))
    item = next(i for i in res.bundle.items if i.verifier_id == V_STATIC)
    assert item.details["files"] == ["calc.py"]          # only Python files are analysed


def test_diff_findings_multiset_ignores_line_moves():
    f = lambda line, msg="m": {"path": "a.py", "code": "F401", "message": msg, "line": line}  # noqa
    assert diff_findings([f(1)], [f(9)]) == []
    assert len(diff_findings([f(1)], [f(1), f(2)])) == 1


# ------------------------------------------------------------------ SBOM
def test_sbom_delta_requirements_and_pyproject():
    d = (mkdiff("requirements.txt", "requests==2.0\nflask>=1\n# c\n",
                "requests==2.31\nFlask>=1\nnumpy[extra]>=1.2,<2\n-r other.txt\n")
         + mkdiff("pyproject.toml", 'x = ["a==1", "py.typed"]\n'.replace(", ", ",\n"),
                  'x = ["a==2", "py.typed",\n"b>=3"]\n'.replace(", ", ",\n"))
         + mkdiff("package.json", "{}\n", '{"a": 1}\n'))
    s = sbom_delta(d)
    r = s["files"]["requirements.txt"]
    assert r["changed"] == {"requests": {"from": "==2.0", "to": "==2.31"}}
    assert r["added"] == {"numpy": ">=1.2,<2"} and r["removed"] == {}
    assert s["unparsed_files"] == ["package.json"]
    assert "py.typed" not in json.dumps(s)


def test_sbom_evidence_recorded_when_dependency_change_is_allowed(env, repo):
    (repo / "requirements.txt").write_bytes(("left-pad==1.0\n").encode())
    diff = GOOD + mkdiff("requirements.txt", "left-pad==1.0\n", "left-pad==1.1\nright-pad==2\n")
    res = env.run(repo, PatchReplayWorker(diff), scope=PatchScope(allow_dependency_changes=True))
    assert res.status == "allowed", res.message
    item = next(i for i in res.bundle.items if i.verifier_id == V_SBOM)
    f = item.details["sbom"]["files"]["requirements.txt"]
    assert f["changed"] == {"left-pad": {"from": "==1.0", "to": "==1.1"}}
    assert f["added"] == {"right-pad": "==2"}
    assert res.bundle.bundle_digest and item.digest


def test_sbom_item_is_benign_without_dependency_files(env, repo):
    res = env.run(repo, PatchReplayWorker(GOOD))
    item = next(i for i in res.bundle.items if i.verifier_id == V_SBOM)
    assert item.verdict == Verdict.ALLOW and item.details["sbom"]["files"] == {}


# ------------------------------------------------------------------ required sets
def test_defaults_l1_keeps_increment1_set_l2_requires_everything(tmp_path, repo):
    assert DEFAULT_REQUIRED_L1 == ALL_VERIFIER_IDS
    assert DEFAULT_REQUIRED_L2 == ALL_VERIFIER_IDS | EXTENDED_VERIFIER_IDS
    e = Env(tmp_path)
    l1 = e.run(repo, PatchReplayWorker(GOOD), autonomy_level=AutonomyLevel.L1)
    assert l1.status == "allowed" and {i.verifier_id for i in l1.bundle.items} == ALL_VERIFIER_IDS
    l2 = e.run(repo, PatchReplayWorker(GOOD))
    assert {i.verifier_id for i in l2.bundle.items} == DEFAULT_REQUIRED_L2


def test_required_sets_are_configurable(tmp_path, repo):
    e = Env(tmp_path)
    e.center = SoftwareEngineeringCenter(e.guard, e.gateway, e.box, allow_unisolated_tests=True,
                                         required_l2=ALL_VERIFIER_IDS | {V_SECRETS})
    res = e.run(repo, PatchReplayWorker(GOOD))
    assert {i.verifier_id for i in res.bundle.items} == ALL_VERIFIER_IDS | {V_SECRETS}
    assert len(SWE_TOOL_NAMES) == 8


def test_deterministic_cheap_checks_precede_sandbox_runs(env, repo):
    res = env.run(repo, PatchReplayWorker(GOOD))
    called = list(res.tools_called)
    assert called.index("swe_policy_check") < called.index("swe_static_analysis") \
        < called.index("swe_run_tests")


# ------------------------------------------------------------------ docker command (no docker)
def test_docker_command_flags_and_read_only_workspace(tmp_path):
    img = "x/y@sha256:" + "a" * 64
    cmd = DockerSandboxRunner(tmp_path, image=img).build_command(["true"])
    assert "--memory-swap" in cmd and cmd[cmd.index("--memory-swap") + 1] == "1g"
    assert any(c.endswith("dst=/workspace") for c in cmd)
    ro = DockerSandboxRunner(tmp_path, image=img, workspace_read_only=True).build_command(["true"])
    assert any(c.endswith("dst=/workspace,readonly") for c in ro)
    for flag in ("--rm", "--network=none", "--read-only", "--cap-drop=ALL", "65532:65532"):
        assert flag in ro


# ------------------------------------------------------------------ real Docker (opt-in)
IMAGE = os.environ.get(
    "AURORA_TEST_DOCKER_IMAGE",
    "mirror.gcr.io/library/python@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34")


def _docker_ready() -> bool:
    if os.environ.get("AURORA_RUN_DOCKER_TESTS") != "1" or not shutil.which("docker"):
        return False
    try:
        r = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=30)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


docker = pytest.mark.skipif(not _docker_ready(), reason="set AURORA_RUN_DOCKER_TESTS=1 and pull the "
                            "digest-pinned image (see SOFTWARE_ENGINEERING_CENTER_INCREMENT_2.md)")

UT_CMD = ("python", "-m", "unittest", "-q")
UT_TEST = ("import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
           "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n\n"
           "if __name__ == '__main__':\n    unittest.main()\n")


class SpyDocker(DockerTestRunner):
    """DockerTestRunner that records every container name it started."""
    def __init__(self, image, **kw):
        super().__init__(image, **kw)
        self.names = []

    def run(self, workdir, argv, timeout_seconds):
        outer = self

        class Spy(DockerSandboxRunner):
            def build_command(self, a, container_name=None):
                cmd = super().build_command(a, container_name)
                outer.names.append(cmd[cmd.index("--name") + 1])
                outer.last = cmd
                return cmd
        return Spy(workdir, image=self._image, timeout_seconds=timeout_seconds,
                   **self._limits).execute(argv)


def _exists(name):
    out = subprocess.run(["docker", "ps", "-a", "-q", "--filter", f"name={name}"],
                         capture_output=True, text=True, timeout=30).stdout
    return bool(out.strip())


@docker
def test_docker_pipeline_runs_tests_baseline_and_all_verifiers_in_a_real_sandbox(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_bytes((CALC).encode())
    (repo / "test_calc.py").write_bytes((UT_TEST).encode())
    runner = SpyDocker(IMAGE, memory_limit="256m", cpu_limit="1.0")
    e = Env(tmp_path, runner=runner, allow_unisolated=False)
    diff = mkdiff("calc.py", CALC, CALC_FIXED)
    failure = "test_calc.py:6: in test_add\ncalc.py:2: AssertionError\n"
    res = e.run(repo, PatchReplayWorker(diff), test_command=UT_CMD, failure_output=failure,
                test_timeout_seconds=90)
    assert res.status == "allowed", res.message
    items = {i.verifier_id: i for i in res.bundle.items}
    assert items[V_TESTS].details["isolation"] == "container"
    assert items[V_BASELINE].details["returncode"] != 0 and items[V_TESTS].details["returncode"] == 0
    assert len(runner.names) == 2 and not any(_exists(n) for n in runner.names)   # removed
    cmd = " ".join(runner.last)
    for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "--memory 256m", "--cpus 1.0",
                 "65532:65532", "--pids-limit"):
        assert flag in cmd


def _sandbox(tmp_path, **kw):
    (tmp_path / "w").mkdir(exist_ok=True)
    return DockerSandboxRunner(tmp_path / "w", image=IMAGE, **kw)


@docker
def test_container_has_no_network(tmp_path):
    code = ("import socket,sys\ntry:\n s=socket.create_connection(('1.1.1.1',53),3)\n"
            "except OSError: sys.exit(0)\nsys.exit(7)\n")
    r = _sandbox(tmp_path, timeout_seconds=60).execute(["python", "-c", code])
    assert r.returncode == 0, r.stderr
    r = _sandbox(tmp_path, timeout_seconds=60).execute(
        ["python", "-c", "import os;print(sorted(os.listdir('/sys/class/net')))"])
    assert r.stdout.strip() == "['lo']"


@docker
def test_container_is_non_root_with_readonly_root_and_no_caps(tmp_path):
    sb = _sandbox(tmp_path, timeout_seconds=60)
    r = sb.execute(["python", "-c", "import os;print(os.getuid(),os.getgid())"])
    assert r.stdout.split() == ["65532", "65532"], r.stderr
    r = sb.execute(["python", "-c", "open('/etc/pwn','w')"])
    assert r.returncode != 0 and "Read-only" in r.stderr
    r = sb.execute(["python", "-c", "print(open('/proc/self/status').read())"])
    assert "CapEff:\t0000000000000000" in r.stdout and "NoNewPrivs:\t1" in r.stdout


@docker
def test_workspace_read_only_option_blocks_writes_rw_allows_them(tmp_path):
    w = tmp_path / "w"
    w.mkdir()
    (w / "f.txt").write_bytes(("x").encode())
    w_code = "open('/workspace/new.txt','w').write('1')"
    ro = DockerSandboxRunner(w, image=IMAGE, timeout_seconds=60, workspace_read_only=True)
    assert ro.execute(["python", "-c", w_code]).returncode != 0
    assert not (w / "new.txt").exists()
    rw = DockerSandboxRunner(w, image=IMAGE, timeout_seconds=60)
    r = rw.execute(["python", "-c", w_code])
    assert r.returncode == 0, r.stderr


@docker
def test_memory_cpu_pid_and_time_limits_are_enforced_and_container_removed(tmp_path):
    names = []

    def spy_runner(cmd, timeout):
        if cmd[:2] == ["docker", "run"]:
            names.append(cmd[cmd.index("--name") + 1])
        return DockerSandboxRunner._run(cmd, timeout)
    sb = _sandbox(tmp_path, timeout_seconds=60, memory_limit="64m", cpu_limit="0.5",
                  pids_limit=32, runner=spy_runner)
    r = sb.execute(["python", "-c", "b=bytearray(400*1024*1024);print('survived')"])
    assert r.returncode == 137 and "survived" not in r.stdout          # OOM-killed
    r = sb.execute(["python", "-c", "print(open('/sys/fs/cgroup/memory.max').read().strip(),"
                    "open('/sys/fs/cgroup/cpu.max').read().strip(),"
                    "open('/sys/fs/cgroup/pids.max').read().strip())"])
    assert r.stdout.split() == [str(64 * 1024 * 1024), "50000", "100000", "32"], r.stdout
    slow = _sandbox(tmp_path, timeout_seconds=4, runner=spy_runner)
    t0 = time.monotonic()
    r = slow.execute(["python", "-c", "import time;time.sleep(60)"])
    assert r.timed_out and r.returncode == 124 and time.monotonic() - t0 < 30
    time.sleep(2)
    assert names and not any(_exists(n) for n in names)                # every container is gone
