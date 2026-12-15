"""Pure, deterministic analysers used by the Increment-2 verifiers (ADR-0009).

* ``scan_added_lines``: high-confidence secret patterns, ONLY on lines a diff adds. Findings carry
  rule / path / line / length and never any part of the matched value (redacted evidence).
* ``sbom_delta``: minimal package name/version deltas parsed from the +/- lines of dependency files
  (requirements*.txt / *.in / constraints*.txt, pyproject.toml PEP 508 lists). No external tooling.
* ``run_ruff`` / ``diff_findings``: ruff on a work copy, findings compared base vs patched.
"""
from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Sequence

from .swe_patch import parse_unified_diff

# ------------------------------------------------------------------ secret scan
_PATTERNS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("private_key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b")),
    ("gcp_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("gcp_service_account", re.compile(r"\"type\"\s*:\s*\"service_account\"")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("slack_webhook", re.compile(
        r"https://hooks\.slack\.com/services/T[A-Z0-9]{6,}/B[A-Z0-9]{6,}/[A-Za-z0-9]{16,}")),
)
_GENERIC = re.compile(
    r"""(?ix)
    (?P<name>[\w.\-]*(?:secret|passw(?:or)?d|passphrase|passwd|token|api[_\-]?key|private[_\-]?key)[\w.\-]*)
    ["']?\s*[:=]\s*
    (?:["'](?P<q>[^"'\s]{12,})["']|(?P<u>[A-Za-z0-9+/_\-=.]{16,})(?=\s*(?:\#.*)?$))""")
# Quoted passphrase containing spaces (e.g. password = "correct horse battery staple"); only for password-like names.
_SPACED = re.compile(
    r"""(?ix)
    (?P<name>[\w.\-]*(?:secret|passw(?:or)?d|passphrase|passwd)[\w.\-]*)
    ["']?\s*[:=]\s*["'](?P<v>[^"'\n]*\s[^"'\n]*)["']""")
# URL with embedded credentials: scheme://user:password@host
_URL_CRED = re.compile(r"\b[a-z][a-z0-9+.\-]{1,20}://[^\s:/@'\"]{1,64}:(?P<v>[^\s@/'\"]{8,})@[^\s'\"]+", re.I)
# Authorization header / bearer credential with a literal value
_BEARER = re.compile(
    r"(?i)(?:\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|token|basic)|\bbearer)\s+"
    r"(?P<v>[A-Za-z0-9._~+/\-]{16,}=*)")
# Prefix-specific keys whose body is validated by _real_token_body (placeholders such as sk_live_xxxxxxxx are ignored)
_PREFIXED = re.compile(r"\b(?:[sr]k_live_|pk_live_|sk-ant-|sk-proj-|sk-)(?P<v>[A-Za-z0-9_\-]{20,})")

# Templating / code markers: the value is a reference, never a literal secret.
_TEMPLATE = re.compile(r"(?i)<[^>]*>|\$\{|\{\{|%\(|os\.environ|getenv|\$\(")
# Placeholder WORDS. A value is only a placeholder when, once these words are removed, nothing secret-looking is left:
# "Zx9Qw3Rt7Yp2Lk5Mn8_sample" must still be scanned (V6-09), "changeme-please" must not.
_PLACEHOLDER_WORDS = re.compile(r"(?i)example|changeme|change_me|placeholder|your[_\-]?|dummy|sample|redacted|"
                                r"replace[_\-]?with|xxxx+|\*{4,}|fixture|not[_\-]?a[_\-]?secret")
MIN_ENTROPY = 3.3
_PURE_ALPHA_MIN_ENTROPY = 3.8        # a long lowercase/alphabetic token that is not an English-like word


def shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in Counter(value).values())


def _is_placeholder(value: str) -> bool:
    if _TEMPLATE.search(value):
        return True
    if not _PLACEHOLDER_WORDS.search(value):
        return False
    rest = _PLACEHOLDER_WORDS.sub("", value)
    alnum = re.sub(r"[^A-Za-z0-9]", "", rest)
    if len(alnum) < 8:
        return True
    # what is left is only short lowercase words ("api_key_here"), not a token
    segs = [x for x in re.split(r"[^A-Za-z0-9]+", rest) if x]
    return all(re.fullmatch(r"[a-z]{1,10}|[A-Z]{1,10}", x) for x in segs) and len(segs) > 1


def _is_code_reference(value: str) -> bool:
    """snake_case / dotted identifiers (a.b.c, user_password_field) are code, not secrets. A separator is required
    (plain lowercase hex such as a1b2c3... is NOT a code reference) and digits must be rare."""
    if "(" in value or not re.fullmatch(r"[a-z_][a-z0-9_.]*", value) or not re.search(r"[_.]", value):
        return "(" in value
    digits = sum(ch.isdigit() for ch in value)
    return digits / len(value) <= 0.15


def _looks_secret(value: str) -> bool:
    if _is_placeholder(value) or len(set(value)) < 6 or _is_code_reference(value):
        return False
    if re.fullmatch(r"[A-Za-z]+", value):       # no digits/symbols: only random-looking strings count, not words
        return shannon_entropy(value) >= _PURE_ALPHA_MIN_ENTROPY
    return shannon_entropy(value) >= MIN_ENTROPY


# words that make a spaced value a human-readable message rather than a passphrase
_MESSAGE_WORDS = re.compile(r"(?i)\b(?:password|passphrase|secret|token|key|enter|invalid|incorrect|required|must|"
                            r"please|error|missing|forgot|reset|change|expired|confirm|wrong|your|the|not|is|are)\b")


def _spaced_passphrase(value: str) -> bool:
    words = value.split()
    if not 3 <= len(words) <= 10 or len(value) < 16 or value.rstrip()[-1:] in ".?!:;" or _is_placeholder(value):
        return False
    if _MESSAGE_WORDS.search(value) or any(ch in value for ch in "{}()[]"):
        return False
    return shannon_entropy(value) >= MIN_ENTROPY


def scan_line(line: str) -> list[str]:
    """Rule names that match one added line (no values returned)."""
    hits = [rule for rule, rx in _PATTERNS if rx.search(line)]
    for m in _GENERIC.finditer(line):
        if _looks_secret(m.group("q") or m.group("u") or ""):
            hits.append("high_entropy_assignment")
    if any(_spaced_passphrase(m.group("v")) for m in _SPACED.finditer(line)):
        hits.append("high_entropy_assignment")
    if any(_looks_secret(m.group("v")) for m in _URL_CRED.finditer(line)):
        hits.append("url_credentials")
    if any(not _is_placeholder(m.group("v")) and shannon_entropy(m.group("v")) >= MIN_ENTROPY
           for m in _BEARER.finditer(line)):
        hits.append("bearer_credential")
    if any(not _is_placeholder(m.group("v")) and len(set(m.group("v"))) >= 8 for m in _PREFIXED.finditer(line)):
        hits.append("prefixed_api_key")
    return hits


def redact_output(text: str) -> str:
    """Replace every line of tool output that looks like it contains a secret (e.g. a traceback
    echoing the offending source line) before it is stored as evidence."""
    return "\n".join("[REDACTED: secret-like line]" if scan_line(ln) else ln
                     for ln in text.split("\n"))


def scan_added_lines(diff: str) -> list[dict[str, Any]]:
    """Findings on added lines only. Each finding: path, line (new-file line), rule, length of the
    offending line. The matched text is never returned."""
    findings: list[dict[str, Any]] = []
    for fp in parse_unified_diff(diff):
        for hunk in fp.hunks:
            line_no = hunk.new_start
            for tag, text in hunk.lines:
                if tag == "-":
                    continue
                if tag == "+":
                    for rule in sorted(set(scan_line(text))):
                        findings.append({"path": fp.path, "line": line_no, "rule": rule,
                                         "line_length": len(text)})
                line_no += 1
    return findings


# ------------------------------------------------------------------ SBOM delta
_REQ = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._\-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?\s*"
                  r"((?:(?:===|==|~=|!=|<=|>=|<|>)[^;,\s]+(?:\s*,\s*(?:===|==|~=|!=|<=|>=|<|>)"
                  r"[^;,\s]+)*)?)\s*(?:;.*)?$")
_QUOTED = re.compile(r"""^\s*["']([^"']+)["']\s*,?\s*(?:\#.*)?$""")


def _is_req_file(path: str) -> bool:
    n = path.casefold().split("/")[-1]
    return any(fnmatch.fnmatchcase(n, p) for p in ("requirements*.txt", "requirements*.in",
                                                   "constraints*.txt"))


def _norm_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).casefold()


def _parse_dep(text: str, *, need_spec: bool) -> tuple[str, str] | None:
    text = text.split(" #")[0].strip()
    if not text or text.startswith(("-", "#", "git+", "http")):
        return None
    m = _REQ.match(text)
    if not m:
        return None
    spec = (m.group(3) or "").replace(" ", "")
    if need_spec and not spec:
        return None
    return _norm_name(m.group(1)), spec or "*"


def sbom_delta(diff: str) -> dict[str, Any]:
    """Per dependency file: added / removed / changed packages with specifier strings. Files of
    other ecosystems are listed under ``unparsed_files`` (changed, but not analysed here)."""
    files: dict[str, Any] = {}
    unparsed: list[str] = []
    from .swe_verifiers import is_dependency_path   # local import: avoids a cycle
    for fp in parse_unified_diff(diff):
        if not is_dependency_path(fp.path):
            continue
        is_req, is_pyproject = _is_req_file(fp.path), fp.path.casefold().endswith("pyproject.toml")
        if not (is_req or is_pyproject):
            unparsed.append(fp.path)
            continue
        old: dict[str, str] = {}
        new: dict[str, str] = {}
        for hunk in fp.hunks:
            for tag, text in hunk.lines:
                if tag not in "+-":
                    continue
                if is_req:
                    dep = _parse_dep(text, need_spec=False)
                else:
                    q = _QUOTED.match(text)
                    dep = _parse_dep(q.group(1), need_spec=True) if q else None
                if dep:
                    (new if tag == "+" else old)[dep[0]] = dep[1]
        added = {k: v for k, v in new.items() if k not in old}
        removed = {k: v for k, v in old.items() if k not in new}
        changed = {k: {"from": old[k], "to": new[k]} for k in new if k in old and old[k] != new[k]}
        files[fp.path] = {"added": dict(sorted(added.items())),
                          "removed": dict(sorted(removed.items())),
                          "changed": dict(sorted(changed.items()))}
    return {"format": "aurora-sbom-delta/v1", "files": dict(sorted(files.items())),
            "unparsed_files": sorted(unparsed)}


# ------------------------------------------------------------------ ruff
DEFAULT_RUFF_SELECT = ("E9", "F")
_CODE = re.compile(r"^[A-Z]{1,4}[0-9]{0,4}$")


_RUFF_OK = False


def _ruff_cmd() -> list[str]:
    """Prefer the ruff executable of this interpreter's environment (faster than ``-m``)."""
    exe = Path(sys.executable).parent / ("ruff.exe" if os.name == "nt" else "ruff")
    return [str(exe)] if exe.is_file() else [sys.executable, "-m", "ruff"]


def ruff_available() -> bool:
    """True when ``python -m ruff`` runs (only a positive answer is cached; cold start can take
    ~20 s on a scanned Windows host)."""
    global _RUFF_OK
    if _RUFF_OK:
        return True
    try:
        done = subprocess.run([*_ruff_cmd(), "--version"], capture_output=True,
                              text=True, timeout=120, check=False, shell=False)
    except (OSError, subprocess.SubprocessError):
        return False
    _RUFF_OK = done.returncode == 0
    return _RUFF_OK


def validate_rules(codes: Sequence[str]) -> tuple[str, ...]:
    out = tuple(str(c) for c in codes)
    if any(not _CODE.fullmatch(c) for c in out):
        raise ValueError("invalid ruff rule code")
    return out


def run_ruff(work: Path, rel_files: Sequence[str], select: Sequence[str], ignore: Sequence[str],
             timeout: float) -> list[dict[str, Any]]:
    """Findings for existing ``rel_files`` under ``work`` (``--isolated``: repo config, which a patch
    could edit, is ignored). Raises RuntimeError when ruff cannot give a trustworthy answer."""
    files = [f for f in rel_files if (work / f).is_file()]
    if not files:
        return []
    cmd = [*_ruff_cmd(), "check", "--isolated", "--no-cache", "--output-format",
           "json", "--select", ",".join(select)]
    if ignore:
        cmd += ["--ignore", ",".join(ignore)]
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "COMSPEC", "PATHEXT")}
    try:
        done = subprocess.run([*cmd, "--", *files], cwd=work, env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout,
                              check=False, shell=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"ruff did not run: {type(exc).__name__}") from exc
    if done.returncode not in (0, 1):        # 2 = ruff error / config error
        raise RuntimeError(f"ruff failed (rc={done.returncode})")
    try:
        raw = json.loads(done.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError("ruff output unreadable") from exc
    out = []
    for r in raw:
        fn = str(Path(str(r.get("filename", ""))).resolve().relative_to(work.resolve())) \
            if r.get("filename") else ""
        out.append({"path": fn.replace("\\", "/"), "code": str(r.get("code")),
                    "message": str(r.get("message", ""))[:200],
                    "line": int((r.get("location") or {}).get("row", 0))})
    return out


def diff_findings(base: Sequence[dict[str, Any]], patched: Sequence[dict[str, Any]]
                  ) -> list[dict[str, Any]]:
    """Findings present in ``patched`` beyond those in ``base`` (multiset difference keyed on
    path/code/message, so pre-existing violations that merely moved lines do not count)."""
    key = lambda f: (f["path"], f["code"], f["message"])      # noqa: E731
    budget = Counter(key(f) for f in base)
    new = []
    for f in sorted(patched, key=lambda f: (f["path"], f["line"])):
        if budget[key(f)] > 0:
            budget[key(f)] -= 1
        else:
            new.append(f)
    return new
