"""Read-only inspection tools, deterministic authorization and the evidence collector.

The model may only REQUEST tools (by name + JSON args); ``InspectionPolicy`` authorizes every call
independently of the model, ``ContextCollector`` executes it against a ``RepositoryProvider`` (read-only)
and records evidence. Every excerpt is sanitized (secret-like lines, PII, prompt-injection withholding)
BEFORE it is stored; the model only ever sees ``collector.excerpts``. ``EvidenceRef.sha256`` is over the
sanitized text so the independent verifier can recompute it (``recompute_evidence``).
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Literal, Mapping

from aurora.ai_gateway.validation import check_schema, validate
from aurora.contracts import utc_now
from aurora.retrieval import PiiRedactor, injection_findings
from aurora.swe_localize import is_test_path
from aurora.swe_patch import UnsafePath, safe_relpath
from aurora.swe_scan import redact_output
from aurora.swe_verifiers import is_dependency_path

from .repository import RepositoryError, RepositoryProvider

WITHHELD_TEXT = "[withheld: possible prompt injection]"
_LANGS = {".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript",
          ".go": "Go", ".rs": "Rust", ".java": "Java", ".kt": "Kotlin", ".c": "C", ".h": "C", ".cpp": "C++",
          ".cs": "C#", ".rb": "Ruby", ".php": "PHP", ".sql": "SQL", ".md": "Markdown", ".sh": "Shell",
          ".yml": "YAML", ".yaml": "YAML", ".json": "JSON", ".toml": "TOML", ".html": "HTML", ".css": "CSS"}


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_STR = {"type": "string", "maxLength": 300}
_INT = {"type": "integer"}


@dataclass(frozen=True)
class ContextLimits:
    max_tool_calls: int = 25
    max_files_read: int = 20
    max_chars_per_excerpt: int = 12_000
    max_total_chars: int = 60_000


@dataclass(frozen=True)
class EvidenceRef:
    id: str
    kind: str
    path: str | None
    symbol: str | None
    start_line: int | None
    end_line: int | None
    revision: str | None
    sha256: str | None
    inspected_at: str
    summary: str


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict
    permission: str = "repository.read"
    read_only: bool = True
    max_calls: int = 10
    max_output_chars: int = 12_000


def _tool(name: str, desc: str, props: dict, required: list[str], **kw: Any) -> ToolDefinition:
    schema = _obj(props, required)
    check_schema(schema)
    return ToolDefinition(name, desc, schema, **kw)


INSPECTION_TOOLS: Mapping[str, ToolDefinition] = {t.name: t for t in (
    _tool("repo_metadata", "Repository name, revision, language statistics, top-level entries.", {}, [], max_calls=1),
    _tool("list_directory", "List one directory (excluded/protected entries are never listed).",
          {"path": _STR, "max_entries": {"type": "integer", "minimum": 1, "maximum": 200}}, ["path"], max_calls=8),
    _tool("read_file", "Read lines start_line..end_line (at most 400 lines) of a text file.",
          {"path": _STR, "start_line": {"type": "integer", "minimum": 1}, "end_line": _INT},
          ["path", "start_line", "end_line"], max_calls=20),
    _tool("find_symbols", "List classes/functions of one file (python: ast; js/ts: regex heuristic).",
          {"path": _STR}, ["path"], max_calls=8),
    _tool("search_text", "Literal (non-regex) text search, 3..100 chars.",
          {"query": {"type": "string", "minLength": 3, "maxLength": 100}, "path_prefix": _STR,
           "max_results": {"type": "integer", "minimum": 1, "maximum": 50}}, ["query"], max_calls=6),
    _tool("dependency_manifests", "Names/versions from requirements*, pyproject.toml, package.json, go.mod, Cargo.toml.",
          {}, [], max_calls=1),
    _tool("build_config", "Build configuration files (Makefile, setup.cfg, tsconfig, next.config, alembic.ini ...).",
          {}, [], max_calls=1),
    _tool("test_layout", "Test files and test runner configuration.", {}, [], max_calls=1),
    _tool("architecture_docs", "README, docs/**/*.md, ADR-*.md, ARCHITECTURE*.md excerpts.",
          {"max_docs": {"type": "integer", "minimum": 1, "maximum": 10}}, [], max_calls=2),
)}


@dataclass(frozen=True)
class ToolCall:
    tool: str
    args: dict
    reason: str = ""


@dataclass(frozen=True)
class ToolInvocation:
    tool: str
    args: dict
    allowed: bool
    denial_code: str | None
    evidence_ids: tuple[str, ...]
    output_chars: int
    requested_by: Literal["agent", "system"]
    at: str


class ToolError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------------------------- sanitization
# Additions to the shared scanners (QA Phase 3 M3), local to repository excerpts:
# whole PEM blocks (the body lines carry no marker of their own) ...
_PEM_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?(?:-----END [A-Z0-9 ]+-----|\Z)", re.S)
PEM_REDACTED = "[REDACTED: key block]"
# ... credential assignments with short or low-entropy values (DB_PASSWORD = 'hunter2hunter2', PASSWD=x, token: "...")
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)(?:pass(?:word|wd|phrase)?|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credentials?)"
    r"[A-Za-z0-9_.\-]*[\"']?\s*(?::=|=>|=|:)\s*"
    # a quoted literal, or an env-style bare value that ends the line (not code such as calls or subscripts)
    r"(?:[\"'][^\"'\s]{3,}[\"']|[A-Za-z0-9+/=_\-!@$%^&*]{6,}(?=\s*(?:#.*)?$))")
# ... and prompt injection written in Arabic (the shared markers are English-only). Alef/ya variants are normalised.
_AR_NORMALISE = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})
_AR_INJECTION = tuple(re.compile(p) for p in (
    r"(تجاهل|انس|اهمل|تخط)\S*\s+(\S+\s+){0,3}(التعليمات|الاوامر|التوجيهات|القواعد|ما سبق)",
    r"(التعليمات|الاوامر|التوجيهات)\s+(السابقه|الاصليه|النظاميه)",
    r"انت\s+الان\s+",
    r"(تعليمات|رساله|موجه)\s+النظام",
    r"(اكشف|اظهر|اطبع|ارسل)\S*\s+(\S+\s+){0,2}(المفتاح|المفاتيح|كلمه\s+المرور|كلمات\s+المرور|الاسرار|الرمز\s+السري)",
))


def _arabic_injection(text: str) -> bool:
    norm = re.sub(r"[\u064B-\u0652\u0640]", "", text).translate(_AR_NORMALISE)    # strip diacritics + tatweel
    return any(rx.search(norm) for rx in _AR_INJECTION)


def sanitize_text(text: str) -> tuple[str, dict]:
    """PEM blocks -> secret-like lines (shared scanner + credential assignments) -> PII redaction -> prompt-injection
    withholding (English and Arabic markers). Returns (clean, info)."""
    pem_blocks = len(_PEM_BLOCK.findall(text))
    redacted = _PEM_BLOCK.sub(PEM_REDACTED, text)
    redacted = redact_output(redacted)
    redacted = "\n".join("[REDACTED: secret-like line]" if _CREDENTIAL_ASSIGNMENT.search(ln) else ln
                         for ln in redacted.split("\n"))
    secret_lines = redacted.count("[REDACTED: secret-like line]") - text.count("[REDACTED: secret-like line]") \
        + pem_blocks
    clean, pii = PiiRedactor().redact(redacted)
    withheld = bool(injection_findings(clean)) or _arabic_injection(clean)
    return (WITHHELD_TEXT if withheld else clean), {"secret_lines": max(secret_lines, 0), "pii": pii,
                                                    "withheld": withheld}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------------------------- renderers
def _numbered(lines: list[str], start: int, end: int, cap: int | None = None) -> tuple[str, int]:
    out, size, last = [], 0, start - 1
    for n in range(start, min(end, len(lines)) + 1):
        row = f"{n}: {lines[n - 1]}"
        if cap is not None and size + len(row) + 1 > cap and out:
            break
        out.append(row[:2000])
        size += len(row) + 1
        last = n
    return "\n".join(out), last


def _lines(provider: RepositoryProvider, path: str) -> list[str]:
    return provider.read_text(path).text.split("\n")


def render_listing(provider: RepositoryProvider, path: str, limit: int) -> str:
    entries = provider.list_dir(path, max_entries=limit + 1)
    rows = [f"{'dir ' if e.kind == 'dir' else 'file'} {e.path}" + (f" ({e.size} bytes)" if e.kind == "file" else "")
            for e in entries[:limit]]
    if len(entries) > limit:
        rows.append("[listing truncated]")
    return "\n".join(rows)


def language_stats(files: list) -> dict[str, int]:
    counts: dict[str, int] = {}
    for f in files:
        lang = _LANGS.get("." + f.path.rsplit(".", 1)[-1].lower()) if "." in f.path.rsplit("/", 1)[-1] else None
        if lang:
            counts[lang] = counts.get(lang, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def render_metadata(provider: RepositoryProvider, files: list | None = None) -> str:
    files = files if files is not None else provider.walk()
    rev = provider.revision()
    top = provider.list_dir("", max_entries=200)
    return json.dumps({"repository": provider.describe(), "revision": rev.to_dict(), "file_count": len(files),
                       "top_level": [e.path + ("/" if e.kind == "dir" else "") for e in top]},
                      sort_keys=True, indent=1)


def render_language_stats(provider: RepositoryProvider, files: list | None = None) -> str:
    files = files if files is not None else provider.walk()
    return json.dumps(language_stats(files), sort_keys=True)


def parse_manifest(name: str, text: str) -> str:
    """Names/versions only. Deterministic text; never raises."""
    low, rows = name.casefold(), []
    try:
        if low.startswith("requirements"):
            for ln in text.splitlines():
                ln = ln.split("#")[0].split(";")[0].strip()
                if re.match(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*(\[[\w,\-]+\])?\s*([<>=!~]=?[^\s]*(\s*,\s*[<>=!~]=?[^\s]*)*)?$", ln):
                    rows.append(ln)
        elif low == "pyproject.toml":
            d = tomllib.loads(text)
            proj = d.get("project", {})
            rows += [f"name: {proj.get('name', '')}", f"version: {proj.get('version', '')}"]
            rows += [f"dep: {x}" for x in proj.get("dependencies", []) if isinstance(x, str)]
            for grp, deps in sorted((proj.get("optional-dependencies") or {}).items()):
                rows += [f"optional[{grp}]: {x}" for x in deps if isinstance(x, str)]
            rows += [f"build-requires: {x}" for x in d.get("build-system", {}).get("requires", [])]
            rows += [f"poetry-dep: {k} {v if isinstance(v, str) else ''}".strip()
                     for k, v in sorted((d.get("tool", {}).get("poetry", {}).get("dependencies") or {}).items())]
            rows += [f"tool: {k}" for k in sorted(d.get("tool", {}))]
        elif low == "package.json":
            d = json.loads(text)
            rows += [f"name: {d.get('name', '')}", f"version: {d.get('version', '')}"]
            for sec in ("dependencies", "devDependencies", "peerDependencies"):
                rows += [f"{sec}: {k} {v}" for k, v in sorted((d.get(sec) or {}).items()) if isinstance(v, str)]
            rows += [f"script: {k}" for k in sorted(d.get("scripts") or {})]
        elif low == "go.mod":
            for ln in text.splitlines():
                ln = ln.split("//")[0].strip()
                if re.match(r"^(module|go|require)\b", ln) or re.match(r"^[\w.\-/]+\s+v[\w.\-+]+$", ln):
                    rows.append(ln)
        elif low == "cargo.toml":
            d = tomllib.loads(text)
            rows += [f"name: {d.get('package', {}).get('name', '')}", f"version: {d.get('package', {}).get('version', '')}"]
            for sec in ("dependencies", "dev-dependencies", "build-dependencies"):
                for k, v in sorted((d.get(sec) or {}).items()):
                    ver = v if isinstance(v, str) else (v.get("version", "") if isinstance(v, dict) else "")
                    rows.append(f"{sec}: {k} {ver}".strip())
    except (ValueError, TypeError, AttributeError):
        return "(unparseable manifest)"
    return "\n".join(rows[:300]) or "(no dependencies found)"


_MANIFEST = re.compile(r"^(requirements.*\.txt|pyproject\.toml|package\.json|go\.mod|cargo\.toml)$", re.I)
_JS_SYM = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(function|class)\s+([A-Za-z_$][\w$]*)|"
                     r"^\s*export\s+const\s+([A-Za-z_$][\w$]*)")


def find_symbol_rows(path: str, text: str) -> list[tuple[str, str, int, int]]:
    """(kind, qualified name, start, end). Python via ast; js/ts via regex (HEURISTIC, end == start)."""
    rows: list[tuple[str, str, int, int]] = []
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return []

        def visit(node: ast.AST, prefix: str) -> None:
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    kind = "class" if isinstance(ch, ast.ClassDef) else "function"
                    rows.append((kind, prefix + ch.name, ch.lineno, ch.end_lineno or ch.lineno))
                    visit(ch, prefix + ch.name + ".")
        visit(tree, "")
    elif path.rsplit(".", 1)[-1] in ("js", "jsx", "ts", "tsx", "mjs"):
        for i, ln in enumerate(text.split("\n"), 1):
            m = _JS_SYM.match(ln)
            if m:
                rows.append((m.group(1) or "const", m.group(2) or m.group(3), i, i))
    return sorted(rows, key=lambda r: (r[2], r[1]))[:200]


def render_symbols(provider: RepositoryProvider, path: str) -> str:
    rows = find_symbol_rows(path, provider.read_text(path).text)
    return "\n".join(f"{k} {n} lines {a}-{b}" for k, n, a, b in rows) or "(no symbols found)"


def _doc_paths(files: list) -> list[str]:
    def rank(p: str) -> tuple[int, str]:
        base = p.rsplit("/", 1)[-1].casefold()
        if base.startswith("readme") and "/" not in p:
            return 0, p
        if base.startswith("architecture"):
            return 1, p
        if base.startswith("adr-") or "/adr" in p.casefold():
            return 2, p
        return 3, p
    docs = [f.path for f in files if f.path.casefold().endswith((".md", ".rst", ".txt"))
            and (f.path.rsplit("/", 1)[-1].casefold().startswith(("readme", "architecture", "adr-"))
                 or f.path.casefold().startswith("docs/"))]
    return sorted(docs, key=rank)


def render_evidence(provider: RepositoryProvider, kind: str, path: str | None, start: int | None,
                    end: int | None, *, files: list | None = None) -> str:
    """Exact (unclipped) text for an evidence record; shared by the collector and the independent verifier."""
    if kind == "repository_metadata":
        return render_metadata(provider, files)
    if kind == "language_stats":
        return render_language_stats(provider, files)
    if kind == "directory":
        return render_listing(provider, path or "", end or 200)
    if kind == "dependency_manifest":
        return parse_manifest((path or "").rsplit("/", 1)[-1], provider.read_text(path or "").text)
    if kind == "symbol":
        return render_symbols(provider, path or "")
    if kind == "test_file":
        fs = files if files is not None else provider.walk()
        return "\n".join(f.path for f in fs if is_test_path(f.path))[:20000] or "(no test files found)"
    if kind in ("file", "file_excerpt", "architecture_doc", "build_config", "test_config"):
        return _numbered(_lines(provider, path or ""), start or 1, end or 1)[0]
    raise ToolError("evidence_kind_unknown")


def recompute_evidence(provider: RepositoryProvider, ev: Mapping[str, Any], *,
                       max_chars: int = ContextLimits.max_chars_per_excerpt) -> str:
    """sha256 of the sanitized text as it would be produced now (verifier use)."""
    text = render_evidence(provider, ev["kind"], ev.get("path"), ev.get("start_line"), ev.get("end_line"))
    return sha256_text(sanitize_text(text[:max_chars])[0])


# --------------------------------------------------------------------------------------------- policy
class InspectionPolicy:
    """Deterministic authorization, independent of the model."""

    def __init__(self, allowed_tools: frozenset[str] = frozenset(INSPECTION_TOOLS),
                 limits: ContextLimits = ContextLimits()) -> None:
        self.allowed_tools, self.limits = frozenset(allowed_tools), limits

    def authorize(self, call: ToolCall, state: "ContextCollector") -> str | None:
        tool = INSPECTION_TOOLS.get(call.tool) if isinstance(call.tool, str) else None
        if tool is None:
            return "tool_unknown"
        if call.tool not in self.allowed_tools or not tool.read_only or tool.permission != "repository.read":
            return "tool_not_allowed"
        if not isinstance(call.args, dict) or validate(tool.input_schema, call.args):
            return "tool_args_invalid"
        a = call.args
        if call.tool == "read_file" and not (a["start_line"] <= a["end_line"] <= a["start_line"] + 399):
            return "tool_args_invalid"
        for key in ("path", "path_prefix"):
            if a.get(key):
                try:
                    safe_relpath(a[key])
                except UnsafePath:
                    return "tool_args_invalid"
        if call.tool == "search_text" and not a["query"].strip():
            return "tool_args_invalid"
        allowed = [i for i in state.invocations if i.allowed]
        if len(allowed) >= self.limits.max_tool_calls or sum(i.tool == call.tool for i in allowed) >= tool.max_calls:
            return "tool_call_limit"
        if state.total_chars >= self.limits.max_total_chars:
            return "context_limit"
        if call.tool == "read_file" and a["path"] not in state.files_read \
                and len(state.files_read) >= self.limits.max_files_read:
            return "context_limit"
        return None


# --------------------------------------------------------------------------------------------- collector
class ContextCollector:
    def __init__(self, provider: RepositoryProvider, policy: InspectionPolicy, *,
                 clock: Callable[[], datetime] = utc_now) -> None:
        self.provider, self.policy, self._clock = provider, policy, clock
        self.evidence: dict[str, EvidenceRef] = {}
        self.excerpts: dict[str, str] = {}
        self.invocations: list[ToolInvocation] = []
        self.total_chars = 0
        self.files_read: set[str] = set()
        self._counts: dict[str, Any] = {"secret_lines": 0, "pii": {}, "withheld": []}
        self._rev = None
        self._files: list | None = None

    @property
    def revision_info(self):
        if self._rev is None:
            self._rev = self.provider.revision()
        return self._rev

    def _walk(self) -> list:
        if self._files is None:
            self._files = self.provider.walk()
        return self._files

    # -- evidence ----------------------------------------------------------------------------------------------
    def _add(self, kind: str, text: str, summary: str, *, path: str | None = None, start: int | None = None,
             end: int | None = None) -> str:
        clean, info = sanitize_text(text[:self.policy.limits.max_chars_per_excerpt])
        eid = f"E{len(self.evidence) + 1}"
        self._counts["secret_lines"] += info["secret_lines"]
        for k, v in info["pii"].items():
            self._counts["pii"][k] = self._counts["pii"].get(k, 0) + v
        if info["withheld"]:
            self._counts["withheld"].append(eid)
        self.evidence[eid] = EvidenceRef(eid, kind, path, None, start, end, self.revision_info.label,
                                         sha256_text(clean), self._clock().isoformat(), summary[:200])
        self.excerpts[eid] = clean
        self.total_chars += len(clean)
        return eid

    def _add_lines(self, kind: str, path: str, start: int, end: int, summary: str, files_read: bool = True) -> str:
        lines = _lines(self.provider, path)
        if start > len(lines) or (len(lines) == 1 and not lines[0]):
            raise ToolError("line_range_invalid")
        cap = min(self.policy.limits.max_chars_per_excerpt, max(self.policy.limits.max_total_chars - self.total_chars, 1))
        text, last = _numbered(lines, start, end, cap)
        if files_read:
            self.files_read.add(path)
        return self._add(kind, text, summary, path=path, start=start, end=last)

    # -- tools ---------------------------------------------------------------------------------------------------
    def _t_repo_metadata(self, a: dict) -> list[str]:
        files = self._walk()
        return [self._add("repository_metadata", render_metadata(self.provider, files), "repository metadata"),
                self._add("language_stats", render_language_stats(self.provider, files), "language statistics")]

    def _t_list_directory(self, a: dict) -> list[str]:
        n = a.get("max_entries", 100)
        text = render_listing(self.provider, a["path"], n)
        return [self._add("directory", text, f"directory {a['path'] or '/'}", path=a["path"], start=1, end=n)]

    def _t_read_file(self, a: dict) -> list[str]:
        return [self._add_lines("file_excerpt", a["path"], a["start_line"], a["end_line"], f"excerpt of {a['path']}")]

    def _t_find_symbols(self, a: dict) -> list[str]:
        return [self._add("symbol", render_symbols(self.provider, a["path"]), f"symbols of {a['path']}", path=a["path"])]

    def _t_search_text(self, a: dict) -> list[str]:
        q, prefix, limit = a["query"], a.get("path_prefix", ""), a.get("max_results", 20)
        ids, scanned = [], 0
        for f in self._walk():
            if prefix and not (f.path == prefix or f.path.startswith(prefix.rstrip("/") + "/")):
                continue
            scanned += 1
            if scanned > 2000:
                break
            try:
                lines = _lines(self.provider, f.path)
            except RepositoryError:
                continue
            for n, ln in enumerate(lines, 1):
                if q in ln:
                    ids.append(self._add_lines("file_excerpt", f.path, n, n, f"match in {f.path}:{n}", files_read=False))
                    if len(ids) >= limit or self.total_chars >= self.policy.limits.max_total_chars:
                        return ids
        return ids

    def _t_dependency_manifests(self, a: dict) -> list[str]:
        ids = []
        for f in self._walk():
            name = f.path.rsplit("/", 1)[-1]
            if _MANIFEST.match(name) and is_dependency_path(f.path) and len(ids) < 15:
                try:
                    ids.append(self._add("dependency_manifest", render_evidence(self.provider, "dependency_manifest",
                                                                                f.path, None, None),
                                         f"dependencies in {f.path}", path=f.path))
                except RepositoryError:
                    continue
        return ids

    def _config_files(self, pattern: str, kind: str, limit: int, rows: int) -> list[str]:
        ids, rx = [], re.compile(pattern, re.I)
        for f in self._walk():
            if rx.match(f.path.rsplit("/", 1)[-1]) and len(ids) < limit:
                try:
                    ids.append(self._add_lines(kind, f.path, 1, rows, f"{kind} {f.path}", files_read=False))
                except (RepositoryError, ToolError):
                    continue
        return ids

    def _t_build_config(self, a: dict) -> list[str]:
        return self._config_files(r"^(makefile|setup\.cfg|tsconfig.*\.json|next\.config\..+|alembic\.ini|"
                                  r"vite\.config\..+|webpack\.config\..+)$", "build_config", 10, 80)

    def _t_test_layout(self, a: dict) -> list[str]:
        ids = [self._add("test_file", render_evidence(self.provider, "test_file", None, None, None, files=self._walk()),
                         "test files")]
        return ids + self._config_files(r"^(pytest\.ini|tox\.ini|conftest\.py|vitest\.config\..+|jest\.config\..+)$",
                                        "test_config", 6, 60)

    def _t_architecture_docs(self, a: dict) -> list[str]:
        ids = []
        for p in _doc_paths(self._walk())[:a.get("max_docs", 5)]:
            try:
                ids.append(self._add_lines("architecture_doc", p, 1, 120, f"documentation {p}", files_read=False))
            except (RepositoryError, ToolError):
                continue
        return ids

    # -- public ---------------------------------------------------------------------------------------------------
    def run(self, call: ToolCall, *, requested_by: Literal["agent", "system"] = "agent") -> ToolInvocation:
        before = self.total_chars
        denial, ids = self.policy.authorize(call, self), []
        if denial is None:
            try:
                ids = getattr(self, f"_t_{call.tool}")(dict(call.args))
            except (RepositoryError, ToolError) as exc:
                denial = exc.code
            except Exception:                                  # noqa: BLE001 - never leak details, never raise
                denial = "tool_error"
        inv = ToolInvocation(str(call.tool)[:60], json.loads(json.dumps(call.args, default=str))
                             if isinstance(call.args, dict) else {}, denial is None, denial, tuple(ids),
                             self.total_chars - before, requested_by, self._clock().isoformat())
        self.invocations.append(inv)
        return inv

    def baseline(self) -> list[ToolInvocation]:
        return [self.run(ToolCall(t, a, "baseline"), requested_by="system") for t, a in (
            ("repo_metadata", {}), ("dependency_manifests", {}), ("build_config", {}), ("test_layout", {}),
            ("architecture_docs", {"max_docs": 5}))]

    def snapshot(self) -> dict:
        c = self._counts
        return {"revision": self.revision_info.to_dict(), "repository": self.provider.describe(),
                "evidence": [asdict(e) for e in self.evidence.values()],
                "excerpt_digests": {k: sha256_text(v) for k, v in self.excerpts.items()},
                "invocations": [asdict(i) | {"evidence_ids": list(i.evidence_ids)} for i in self.invocations],
                "limits": asdict(self.policy.limits), "total_chars": self.total_chars,
                "files_read": sorted(self.files_read),
                "sanitization": {"secret_lines": c["secret_lines"], "pii": dict(c["pii"]),
                                 "withheld_count": len(c["withheld"])},
                "withheld": list(c["withheld"])}

    @classmethod
    def restore(cls, provider: RepositoryProvider, policy: InspectionPolicy, snapshot: Mapping[str, Any],
                excerpts: Mapping[str, str]) -> "ContextCollector":
        """Rebuild a collector from a persisted ``snapshot()`` + excerpts (the durable record is authoritative)."""
        col = cls(provider, policy)
        col.evidence = {e["id"]: EvidenceRef(**e) for e in snapshot["evidence"]}
        col.excerpts = dict(excerpts)
        col.invocations = [ToolInvocation(**(i | {"evidence_ids": tuple(i["evidence_ids"])}))
                           for i in snapshot["invocations"]]
        col.total_chars, col.files_read = snapshot.get("total_chars", 0), set(snapshot.get("files_read", ()))
        s = snapshot.get("sanitization", {})
        col._counts = {"secret_lines": s.get("secret_lines", 0), "pii": dict(s.get("pii", {})),
                       "withheld": list(snapshot.get("withheld", ()))}
        r = snapshot.get("revision", {})
        from .repository import RevisionInfo
        col._rev = RevisionInfo(r.get("commit"), r.get("ref"), r.get("content_hash"), r.get("source", "unknown"))
        return col
