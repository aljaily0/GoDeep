"""Execution + evidence recording.

Only units the planner selected are executed, one framework invocation per profile (argv list, no shell).
Fingerprints are captured BEFORE the run and recomputed AFTER; if inputs changed mid-run the result is
recorded as ERROR/changed_during_run, never PASSED.  Only units that actually ran get a record.
Recorded output is bounded (4 KB), secret-redacted, and never contains the environment.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import secrets
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from . import manifest as mf
from . import schema
from .changes import head_sha, worktree_dirty
from .validator import Context

MAX_SUMMARY = 4096
ENV_PATTERNS = re.compile(r"connection refused|could not connect|ECONNREFUSED|is not recognized as an internal|command not found|ENOENT|FileNotFoundError: \[WinError 2\]", re.I)
REDACT = [
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@:]+:[^\s/@]+@"), r"\1***:***@"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|authorization|bearer|private[_-]?key)\b(\s*[=:]\s*)\S+"), r"\1\2***"),
    (re.compile(r"\b(AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,})\b"), "***"),
    (re.compile(r"\b[A-Fa-f0-9]{40,}\b"), "***"),
]


def redact(text: str, limit: int = MAX_SUMMARY) -> str:
    for rx, rep in REDACT:
        text = rx.sub(rep, text)
    return text[-limit:] if len(text) > limit else text


def _match_unit(units, f: str):
    f = f.replace("\\", "/").lstrip("./") if f else ""
    if not f:
        return None
    exact = [u for u in units if f in (u["path"], u["rel"])]
    if exact:
        return exact[0]
    suf = [u for u in units if u["path"].endswith("/" + f)]
    return suf[0] if len(suf) == 1 else None


def parse_junit(path: str, units) -> dict:
    """{unit_id: {passed, failed, skipped, errors, ms, messages[]}}; raises on unparsable XML."""
    res = {}
    for tc in ET.parse(path).getroot().iter("testcase"):
        name, cls = tc.get("name", ""), tc.get("classname", "")
        u = _match_unit(units, tc.get("file") or "")
        if u is None and name.endswith(".py"):
            u = _match_unit(units, name)
        if u is None and cls:
            parts = cls.split(".")
            for k in range(len(parts), 0, -1):
                u = _match_unit(units, "/".join(parts[:k]) + ".py")
                if u:
                    break
        if u is None:
            continue
        r = res.setdefault(u["id"], {"passed": 0, "failed": 0, "skipped": 0, "errors": 0, "ms": 0, "messages": []})
        r["ms"] += int(float(tc.get("time") or 0) * 1000)
        bad = tc.find("failure"), tc.find("error")
        if bad[0] is not None:
            r["failed"] += 1; r["messages"].append(f"{name}: {(bad[0].get('message') or '')[:300]}")
        elif bad[1] is not None:
            r["errors"] += 1; r["messages"].append(f"{name}: {(bad[1].get('message') or '')[:300]}")
        elif tc.find("skipped") is not None:
            r["skipped"] += 1
        else:
            r["passed"] += 1
    return res


def parse_vitest(path: str, units, root: Path) -> dict:
    res = {}
    for tr in json.loads(Path(path).read_text("utf-8")).get("testResults", []):
        try:
            rel = Path(tr["name"]).resolve().relative_to(Path(root).resolve()).as_posix()
        except (ValueError, OSError):
            continue
        u = next((x for x in units if x["path"] == rel), None)
        if u is None:
            continue
        a = tr.get("assertionResults", [])
        r = {"passed": sum(x.get("status") == "passed" for x in a), "failed": sum(x.get("status") == "failed" for x in a),
             "skipped": sum(x.get("status") in ("skipped", "pending", "todo") for x in a), "errors": 0,
             "ms": max(0, int(tr.get("endTime", 0) - tr.get("startTime", 0))), "messages": [(tr.get("message") or "")[:300]]}
        if tr.get("status") == "failed" and not r["failed"]:
            r["errors"] = 1
        res[u["id"]] = r
    return res


_CREATE_SUSPENDED = 0x00000004


class _KillJob:
    """Windows Job Object holding a test process and ALL its descendants. taskkill /T follows parent PIDs, and an MSYS
    bash -> subshell -> python chain breaks that chain, so a grandchild could survive the deadline and keep the output pipe
    (and a database session) open. Job membership is inherited by every child process, whatever its parent PID says.
    The process is started suspended, assigned, then resumed, so no child can be created outside the job."""

    def __init__(self, k32, handle):
        self.k32, self.handle = k32, handle

    @classmethod
    def attach(cls, proc):
        import ctypes
        from ctypes import wintypes
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
            k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
            k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
            k32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
            k32.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            job = k32.CreateJobObjectW(None, None)
            if not job:
                raise OSError("CreateJobObject failed")
            info = _ExtendedLimits()
            info.basic.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(job)
                raise OSError("SetInformationJobObject failed")
            if not k32.AssignProcessToJobObject(job, int(proc._handle)):
                k32.CloseHandle(job)
                raise OSError("AssignProcessToJobObject failed")
            return cls(k32, job), ""
        except Exception as e:  # noqa: BLE001 - fall back to taskkill /T only; the evidence note says so
            return None, f"job object unavailable ({type(e).__name__}): tree kill falls back to taskkill /T"
        finally:
            _resume(proc)

    def active(self) -> int:
        import ctypes
        acct = _BasicAccounting()
        if self.k32.QueryInformationJobObject(self.handle, 1, ctypes.byref(acct), ctypes.sizeof(acct), None):
            return int(acct.ActiveProcesses)
        return 0

    def terminate(self) -> str:
        n = self.active()
        ok = self.k32.TerminateJobObject(self.handle, 1)
        return f"job object terminated ({n} process(es))" if ok else "job object termination failed"

    def close(self) -> int:
        left = self.active()
        self.k32.CloseHandle(self.handle)  # KILL_ON_JOB_CLOSE: anything still in the job is killed here
        self.handle = None
        return left


def _resume(proc):
    import ctypes
    try:
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = (ctypes.c_void_p,)
        ntdll.NtResumeProcess(int(proc._handle))
    except Exception:  # noqa: BLE001 - a process that cannot be resumed is caught by the deadline
        pass


if os.name == "nt":
    import ctypes as _ct
    from ctypes import wintypes as _wt

    class _BasicLimits(_ct.Structure):
        _fields_ = [("PerProcessUserTimeLimit", _ct.c_longlong), ("PerJobUserTimeLimit", _ct.c_longlong), ("LimitFlags", _wt.DWORD),
                    ("MinimumWorkingSetSize", _ct.c_size_t), ("MaximumWorkingSetSize", _ct.c_size_t), ("ActiveProcessLimit", _wt.DWORD),
                    ("Affinity", _ct.c_size_t), ("PriorityClass", _wt.DWORD), ("SchedulingClass", _wt.DWORD)]

    class _IoCounters(_ct.Structure):
        _fields_ = [(n, _ct.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _ExtendedLimits(_ct.Structure):
        _fields_ = [("basic", _BasicLimits), ("io", _IoCounters), ("ProcessMemoryLimit", _ct.c_size_t), ("JobMemoryLimit", _ct.c_size_t),
                    ("PeakProcessMemoryUsed", _ct.c_size_t), ("PeakJobMemoryUsed", _ct.c_size_t)]

    class _BasicAccounting(_ct.Structure):
        _fields_ = [("TotalUserTime", _ct.c_longlong), ("TotalKernelTime", _ct.c_longlong), ("ThisPeriodTotalUserTime", _ct.c_longlong),
                    ("ThisPeriodTotalKernelTime", _ct.c_longlong), ("TotalPageFaultCount", _wt.DWORD), ("TotalProcesses", _wt.DWORD),
                    ("ActiveProcesses", _wt.DWORD), ("TotalTerminatedProcesses", _wt.DWORD)]


def _kill_tree(proc) -> str:
    """Terminate the process AND every descendant (a wrapper such as cmd -> bash -> pytest must not leave the real test
    process running). Returns a short note that is recorded in the evidence summary."""
    try:
        if os.name == "nt":
            r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=60)
            note = f"process tree terminated (taskkill /T exit {r.returncode})"
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
            note = "process group terminated"
    except Exception as e:  # noqa: BLE001 - fall back to the direct child; the note says so
        note = f"tree termination failed: {type(e).__name__}"
    try:
        proc.kill()
    except OSError:
        pass
    return note


def execute(argv, cwd, env, timeout):
    """Run argv with an ENFORCED deadline. Returns (returncode | None, output, timed_out, cleanup_note).
    subprocess.run(timeout=) kills only the direct child and then waits for the output pipe, which a surviving grandchild
    keeps open, so it could hang forever; here the whole tree is terminated and every wait is bounded."""
    kw = {"creationflags": _CREATE_SUSPENDED} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
    job, job_note = _KillJob.attach(proc) if os.name == "nt" else (None, "")
    chunks: list[bytes] = []

    def _read():
        for block in iter(lambda: proc.stdout.read1(65536), b""):
            chunks.append(block)

    reader = threading.Thread(target=_read, name="aurora-test-output", daemon=True)
    reader.start()
    timed_out, note = False, ""
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out, rc = True, None
        note = (job.terminate() + "; " if job else "") + _kill_tree(proc)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            note += "; the direct child did not exit"
    if job:  # closing the job kills every descendant still inside it (KILL_ON_JOB_CLOSE): no orphaned test workers
        left = job.close()
        if left:
            note = (note + "; " if note else "") + f"{left} leftover descendant process(es) terminated with the job"
    if job_note:
        note = (note + "; " if note else "") + job_note
    reader.join(timeout=30)
    if reader.is_alive():
        note = (note + "; " if note else "") + "output pipe still held by a descendant (not waited for)"
    return rc, b"".join(chunks).decode("utf-8", "replace"), timed_out, note


def _classify(r, output, timed_out):
    if timed_out:
        return "timeout"
    if ENV_PATTERNS.search(output or ""):
        return "environment"
    return "assertion" if r["failed"] else "error"


def _result(r):
    if r["failed"]:
        return "FAILED"
    if r["errors"]:
        return "ERROR"
    return "PASSED" if r["passed"] else "SKIPPED_ALL"


_STATE = {"PASSED": "VALID", "FAILED": "FAILED", "ERROR": "FAILED", "BLOCKED": "BLOCKED", "SKIPPED_ALL": "UNKNOWN"}


def _sig(fp):
    return [fp[k] for k in ("test_source_hash", "deps_hash", "config_hash", "env_hash", "dependency_fingerprint")]


def make_record(ctx, unit, fp, result, counts, ms, failure_class, summary, started, sha, dirty, run_id):
    rec = {
        "schema_version": schema.SCHEMA_VERSION, "run_id": run_id, "repo_identity": ctx.identity, "test_id": unit["id"],
        "profile": unit["profile"], "test_path": unit["path"], "test_name": posixpath.basename(unit["path"]),
        "framework": ctx.profile(unit["profile"])["kind"], "command": fp["command"], "command_hash": fp["command_hash"],
        "result": result, "state": _STATE[result], "test_source_hash": fp["test_source_hash"], "deps": fp["deps"],
        "deps_hash": fp["deps_hash"], "deps_uncertain": fp["deps_uncertain"], "config_files": fp["config_files"],
        "config_hash": fp["config_hash"], "env_facts": fp["env_facts"], "env_hash": fp["env_hash"],
        "dependency_files": fp["dependency_files"], "dependency_fingerprint": fp["dependency_fingerprint"],
        "security_scope": fp["security_scope"], "commit_sha": sha, "worktree_dirty": dirty, "started_at": started,
        "duration_ms": int(ms), "counts": {k: int(counts[k]) for k in ("passed", "failed", "skipped", "errors")},
        "failure_class": failure_class, "output_summary": redact(summary), "source": "local",
    }
    rec["record_hash"] = schema.record_hash(rec)
    if ctx.key:
        rec["hmac"] = schema.sign(ctx.key, rec["record_hash"])
    errs = schema.validate(rec)
    if errs:
        raise RuntimeError("internal error: generated record violates schema: " + "; ".join(errs[:3]))
    return rec


def run_plan(ctx: Context, store, plan: dict, timeout_override=None, log=print) -> dict:
    """Execute selected units; returns {executed:[...], records:[...]}."""
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)
    sha, dirty = head_sha(ctx.root), worktree_dirty(ctx.root)
    sel = [u for u in plan["units"] if u["selected"]]
    executed, records = [], []
    for prof in sorted({u["profile"] for u in sel}):
        pr = ctx.profile(prof)
        units = [{"id": u["id"], "path": u["path"], "profile": prof, "rel": mf.rel_to_cwd(pr, u["path"])} for u in sel if u["profile"] == prof]
        fps = {u["id"]: ctx.fingerprint(u) for u in units}  # captured BEFORE execution
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        t0, timed_out, out_text, rc = time.time(), False, "", None
        with tempfile.TemporaryDirectory(prefix="aurora-test-") as tmp:
            junit, jout = str(Path(tmp, "junit.xml")), str(Path(tmp, "out.json"))
            argv = mf.expand_command(pr, mf.command_template(pr, [u["path"] for u in units]), junit, jout)
            env = dict(os.environ)
            env.update(pr["env"])
            log(f"[run] {prof}: {len(units)} unit(s)")
            # Close the hash-cache write transaction before the (long) test run: an open rollback journal must not
            # exist on disk while arbitrary test code executes (a stray "-journal" directory made the store unusable).
            store.db.commit()
            deadline = timeout_override or pr["timeout_s"]
            try:
                rc, out_text, timed_out, note = execute(argv, Path(ctx.root, pr["cwd"]), env, deadline)
                if timed_out:
                    out_text += f"\n[engine] deadline of {deadline}s exceeded: {note}"
                    log(f"[run] {prof}: TIMEOUT after {deadline}s - {note}")
                elif note:
                    out_text += f"\n[engine] {note}"
            except OSError as e:
                out_text = f"cannot start command: {e} ENOENT"
            wall_ms = (time.time() - t0) * 1000
            parsed, parse_err = {}, None
            try:
                if pr["kind"] == "pytest" and Path(junit).is_file():
                    parsed = parse_junit(junit, units)
                elif pr["kind"] == "vitest" and Path(jout).is_file():
                    parsed = parse_vitest(jout, units, ctx.root)
                elif pr["kind"] == "tsc" and rc is not None:
                    parsed = {units[0]["id"]: {"passed": int(rc == 0), "failed": int(rc != 0), "skipped": 0, "errors": 0, "ms": wall_ms,
                                               "messages": [] if rc == 0 else [out_text[-1500:]]}}
            except (ET.ParseError, ValueError, OSError) as e:
                parse_err = f"unparsable result file: {type(e).__name__}"
        post = Context(ctx.root, ctx.manifest, None, use_cache=False)  # fresh fingerprints, no cache
        for u in units:
            r = parsed.get(u["id"])
            fp = fps[u["id"]]
            if r is None:  # ran but produced no per-unit data
                if rc in (0, 5) and not timed_out and pr["kind"] == "pytest" and not parse_err:
                    r = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0, "ms": 0, "messages": []}  # every test deselected
                else:
                    r = {"passed": 0, "failed": 0, "skipped": 0, "errors": 1, "ms": wall_ms, "messages": [parse_err or f"no result for unit (exit code {rc})"]}
            result = _result(r)
            fclass = "" if result in ("PASSED", "SKIPPED_ALL") else _classify(r, out_text, timed_out)
            if timed_out and result == "PASSED":
                result, fclass = "ERROR", "timeout"
            summary = "; ".join(m for m in r["messages"] if m) or (out_text[-1500:] if result not in ("PASSED", "SKIPPED_ALL") else "")
            if timed_out:  # always record the deadline and the process-tree cleanup, whatever the parsed messages say
                summary = (summary + "; " if summary else "") + out_text[out_text.rfind("[engine]"):] if "[engine]" in out_text else summary
            if result == "PASSED" and _sig(post.fingerprint(u)) != _sig(fp):
                result, fclass, summary = "ERROR", "changed_during_run", "inputs changed while the test was running; result not trusted"
            rec = make_record(ctx, u, fp, result, r, r["ms"], fclass, summary, started, sha, dirty, run_id)
            store.add_record(rec)
            records.append(rec)
            executed.append({"id": u["id"], "result": result, "failure_class": fclass, "counts": rec["counts"], "duration_ms": rec["duration_ms"]})
    store.write_run(run_id, {"run_id": run_id, "executed": executed, "commit_sha": sha, "plan_counts": plan["counts"]})
    return {"run_id": run_id, "executed": executed, "records": records}
