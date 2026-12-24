"""External Data Egress Firewall: external AI providers may receive ONLY minimal, generic, public technical queries.

Owner directive (binding): private source code, repository content, internal names/paths/identifiers, stack traces,
secrets, PII, tenant/customer data, prompts and agent memory never leave the host, not even partially redacted.
Redaction alone never authorises anything: a text that needs redacting is DENIED.

Design:
  * Default deny, fail closed: any detector that fires, any exception, any missing input => denied.
  * ``EgressFirewall.evaluate`` inspects the exact text that would be sent; ``evaluate_call`` inspects the exact
    ``ProviderCall`` (system prompt, user message, tools, schema, correlation id) the gateway is about to dispatch.
  * Detection is heuristic and multi-technique (see ``_DETECTORS``); it cannot PROVE the absence of leakage. It is one
    layer next to the kernel rules in the gateway (purpose allow-list, single-message structure, local-only for
    everything else) and the local query normaliser, which is the primary way a private request becomes a public one.
  * Decisions never carry the original text. Audit data holds the normalised query only when it was ALLOWED, plus its
    sha256, length and detector category names.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from dataclasses import dataclass
from functools import lru_cache
from ipaddress import ip_address
from typing import Any, Callable, Iterable, Mapping, Protocol
from urllib.parse import urlsplit

from aurora.retrieval import Classification, injection_findings
from aurora.swe_scan import scan_line, shannon_entropy

from . import classification as clf
from .contracts import (CAP_STRUCTURED, CAP_TEXT, AIRequest, GatewayDenied, Message, Principal, ProviderCall)

PUBLIC_KNOWLEDGE = "public_knowledge"
EGRESS_NORMALIZATION = "egress_normalization"
EXTERNAL_PURPOSES = frozenset({PUBLIC_KNOWLEDGE})       # kernel rule: the only purpose that may reach an external provider
CATEGORIES = ("official_docs", "best_practices", "public_examples", "package_lookup", "standards")
MAX_QUERY_CHARS = 400
POLICY_VERSION = "1"

# Fixed, trusted system prompt of every external public-knowledge call. Callers cannot supply or alter it.
PUBLIC_SYSTEM_PROMPT = (
    "You answer general, public technical questions from publicly available knowledge. You have no access to any "
    "private repository, file, credential, customer data or conversation history, and you must not ask for them. "
    "Answer concisely and neutrally. Do not include executable commands that fetch and run remote code.")

NORMALIZER_SYSTEM_PROMPT = (
    "Rewrite the user's request as ONE short, generic, public technical question that contains no private source "
    "code, file or repository names, project, company or person names, hostnames, addresses, identifiers, secrets, "
    "log or error text. Keep only the general technical concept. Reply as JSON {\"category\": one of "
    + ", ".join(CATEGORIES) + ", \"query\": the question}. If no safe generic question exists, use an empty query.")


# ------------------------------------------------------------------------------------------------ types
@dataclass(frozen=True)
class OutboundPublicQuery:
    """A candidate public query. Canonical form: NFKC, single spaces, no line breaks."""
    category: str
    query: str

    def __post_init__(self) -> None:
        if self.category not in CATEGORIES:
            raise ValueError("unknown egress category")
        if not isinstance(self.query, str):
            raise ValueError("query must be text")
        canon = canonical(self.query)
        if not canon or len(canon) > MAX_QUERY_CHARS:
            raise ValueError("query empty or too long")
        object.__setattr__(self, "query", canon)


@dataclass(frozen=True)
class EgressPolicy:
    """Host-supplied firewall policy. ``enabled=False`` (default) denies every external request."""
    enabled: bool = False
    allowed_categories: tuple[str, ...] = CATEGORIES
    max_query_chars: int = 200
    max_query_lines: int = 1
    allowed_providers: tuple[str, ...] = ()
    private_terms: tuple[str, ...] = ()            # repository / project / org names, internal hostnames (host supplied)
    allowed_url_hosts: tuple[str, ...] = ()        # public documentation hosts; empty = any URL is denied
    policy_version: str = POLICY_VERSION


@dataclass(frozen=True)
class EgressDecision:
    allowed: bool
    reasons: tuple[str, ...]
    detections: tuple[str, ...]                    # detector category names that fired (never the matched text)
    normalized_query: str | None                   # only when allowed
    query_sha256: str                              # sha256 of the evaluated text (the text itself is never stored)
    policy_version: str
    category: str | None = None
    query_chars: int = 0

    @property
    def removed_categories(self) -> tuple[str, ...]:
        return self.detections

    def audit(self, *, provider: str | None, host: str | None) -> dict[str, Any]:
        return {"decision": "allowed" if self.allowed else "denied", "category": self.category,
                "normalized_query": self.normalized_query if self.allowed else None,
                "query_sha256": self.query_sha256, "query_chars": self.query_chars,
                "reasons": list(self.reasons), "detections": list(self.detections),
                "policy_version": self.policy_version, "provider": provider, "host": host}


def canonical(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


# ------------------------------------------------------------------------------------------------ detectors
def _rx(p: str, f: int = 0) -> "re.Pattern[str]":
    return re.compile(p, f)


_I, _M = re.I, re.M
_CODE: dict[str, "re.Pattern[str]"] = {
    "code_def": _rx(r"\b(?:def|fn|func|function|sub)\s+[A-Za-z_$][\w$]*\s*\("),
    "code_class": _rx(r"\b(?:class|struct|interface|trait|impl)\s+[A-Za-z_$][\w$]*\s*(?:[:({<]|extends\b|implements\b)"),
    "code_import": _rx(r"^\s*(?:import\s+[\w.*]+(?:\s+as\s+\w+)?\s*;?\s*$|import\s+[\w.{}*, ]+\s+from\s+['\"]"
                       r"|from\s+[\w.]+\s+import\s+[\w*]|using\s+[\w.]+\s*;|use\s+[\w:]+\s*;|package\s+[\w.]+\s*;)", _M),
    "code_return": _rx(r"\breturn\s+(?:null\b|None\b|true\b|false\b|True\b|False\b|[\w$.]+\(|\[|\{|\"|'|[\w$.]+\s*;)"),
    "code_decl": _rx(r"\b(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*=|"
                     r"\b(?:public|private|protected|static|final)\s+[\w<>\[\],.]+\s+[A-Za-z_$][\w$]*\s*[=;(]"),
    "code_preprocessor": _rx(r"#\s*(?:include|define|pragma|ifdef|ifndef)\b|^#!", _M),
    "code_arrow": _rx(r"\)\s*(?:=>|->)|=>\s*[{(]"),
    "code_comment": _rx(r"(?:^|\s)//\s?\S|/\*|\*/|<!--|(?:^|\s)#\s+\S", _M),
    "code_decorator": _rx(r"(?:^|\s)@[A-Za-z_][\w.]*\s*(?:\(|$)", _M),
    "code_call": _rx(r"\b[A-Za-z_$][\w$.]*\([^()\n]*[,'\"=][^()\n]*\)|\b[A-Za-z_$][\w$]*\.[A-Za-z_$][\w$]*\([^()\n]+\)"),
    "code_assignment": _rx(r"(?<![=!<>\w])[A-Za-z_][\w.\[\]]*\s*(?:[+\-*/|&?:]|\|\||&&|\?\?)?=(?![=>])\s*\S"),
    "code_markup": _rx(r"</[A-Za-z][\w:-]*>|<[A-Za-z][\w:-]*\s+[\w:-]+\s*="),
    "sql_statement": _rx(r"\b(?:select\s+[\w*,.\s`\"()]+\s+from\s+\w|insert\s+into\s+\w|update\s+\w+\s+set\s+\w|"
                         r"delete\s+from\s+\w|drop\s+(?:table|database)\s+\w|create\s+(?:table|index|database)\s+\w|"
                         r"alter\s+table\s+\w)", _I),
    "json_blob": _rx(r"[{\[]\s*\"[^\"\n]{1,60}\"\s*:|\"[\w.-]{1,60}\"\s*:\s*[\"\[{\dtfn-]"),
    "code_diff": _rx(r"^(?:diff --git |@@ -\d+(?:,\d+)? \+\d+|--- (?:a/|/dev/null)|\+\+\+ (?:b/|/dev/null)|index [0-9a-f]{6,}\.\.)",
                     _M),
}
_FENCE = _rx(r"```|~~~|`[^`\n]+`")
_YAML_LINE = _rx(r"^\s*(?:-\s+)?[\w.\-]+:(?:\s+\S|$)", _M)
_PATH_PATTERNS: tuple["re.Pattern[str]", ...] = (
    _rx(r"(?<![\w])[A-Za-z]:[\\/]"),                                   # C:\ or C:/
    _rx(r"\\\\[\w.$\-]+\\"),                                           # UNC
    _rx(r"(?<![\w:/.\-])/(?:[\w.\-@+]+/)*[\w.\-@+]{2,}"),              # /posix/absolute
    _rx(r"(?<![\w])~[/\\]|(?<![\w.])\.{1,2}[/\\]\w|\$HOME\b|%[A-Z_]{3,}%|\$\{?[A-Z_]{3,}\}?[/\\]"),
    _rx(r"\b[\w\-]+(?:[/\\][\w\-.]+)+\.[A-Za-z0-9]{1,6}\b"),            # relative/with.ext
    _rx(r"\b[\w\-]+(?:[/\\][\w\-.]+){2,}\b"),                          # a/b/c
)
_FILENAME = _rx(r"(?<![\w.\-/])([A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]+)*)\.(?:py|pyi|js|jsx|mjs|cjs|ts|tsx|java|kt|go|rs|cs|"
                r"cpp|cc|c|h|hpp|rb|php|swift|scala|sql|sh|bash|ps1|bat|yaml|yml|json|toml|ini|cfg|conf|env|pem|key|"
                r"crt|log|txt|csv|xml|html|css|scss|md|lock|gradle|tf|proto)\b", _I)
_PUBLIC_FILENAMES = frozenset({
    "package.json", "package-lock.json", "tsconfig.json", "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
    "cargo.toml", "cargo.lock", "pom.xml", "build.gradle", "docker-compose.yml", "docker-compose.yaml", "readme.md",
    "tox.ini", "pytest.ini", "nginx.conf", "conftest.py", "go.mod", "go.sum", "makefile", "dockerfile", "vite.config.ts",
    "webpack.config.js", "next.config.js", "eslint.config.js", ".eslintrc.json", "jest.config.js", "yarn.lock",
    "poetry.lock", "gemfile", "composer.json", "main.tf", "robots.txt", "sitemap.xml", "index.html", "style.css"})
_PUBLIC_JS_STEMS = frozenset({"node", "next", "nuxt", "vue", "react", "express", "three", "d3", "angular", "ember",
                              "backbone", "chart", "moment", "socket", "alpine", "preact", "svelte", "electron",
                              "deno", "bun", "p5", "nest", "koa", "knockout", "underscore", "lodash", "require"})
_STACK = (
    _rx(r"Traceback \(most recent call last\)"),
    _rx(r"^\s*File \"[^\"]+\", line \d+", _M),
    _rx(r"\bat\s+[\w$.<>\[\]/]+\s*\((?:[^)\n]*:\d+(?::\d+)?|Native Method|<anonymous>|Unknown Source)\)"),
    _rx(r"^\s*at\s+\S+\s+\(", _M),
    _rx(r"\bline\s+\d+(?:\s*,\s*in\s+\S+)?", _I),
    _rx(r"\.(?:py|js|jsx|ts|tsx|java|go|rs|cs|rb|php|kt|cpp|c|h):\d+"),
    _rx(r"\bCaused by:|\bException in thread\b|\bgoroutine \d+\b|\bpanic:|\bSegmentation fault\b|\bcore dumped\b"),
)
_EXC_MESSAGE = _rx(r"\b[A-Z][A-Za-z0-9_.]*(?:Error|Exception|Warning|Fault|Panic)\s*:\s*\S")
_LOG_LINE = (
    _rx(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"),
    _rx(r"\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b"),
    _rx(r"\[(?:DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL|TRACE)\]"),
    _rx(r"\b(?:DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\s*[:|\-]\s"),
    _rx(r"\b\d{1,2}/[A-Z][a-z]{2}/\d{4}\b"),
    _rx(r"\b(?:pid|tid)[=: ]\d+", _I),
)
_SECRET_EXTRA = (
    _rx(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"),                  # JWT
    _rx(r"\b(?:sk|pk|rk)[-_](?:live|test|proj|ant)?[-_]?[A-Za-z0-9]{16,}"),
    _rx(r"\b(?:AKIA|ASIA)[0-9A-Z]{12,}\b|\bAIza[0-9A-Za-z_\-]{20,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bxox[abprs]-\S{10,}"),
    _rx(r"-----BEGIN [A-Z0-9 ]+-----"),
    _rx(r"\b(?:password|passwd|pwd|passphrase|secret|api[_\- ]?key|access[_\- ]?key|token)\b\s*(?:is|=|:)\s*\S{8,}", _I),
    _rx(r"\bbearer\s+[A-Za-z0-9._~+/\-]{12,}", _I),
    _rx(r"\b[a-z][a-z0-9+.\-]{1,20}://[^\s/@:]+:[^\s/@]+@", _I),                                # creds in URL
)
_URL = _rx(r"\b[a-z][a-z0-9+.\-]{1,20}://[^\s<>\"']+|\bwww\.[^\s<>\"']+", _I)
_INTERNAL_HOST = _rx(r"\b[\w\-]+(?:\.[\w\-]+)*\.(?:local|internal|corp|lan|intranet|home|private|localdomain|"
                     r"invalid)\b|\blocalhost\b", _I)
_BARE_DOMAIN = _rx(r"\b(?:[a-z0-9\-]+\.)+(?:com|org|net|io|dev|ai|co|app|cloud|info|biz|us|uk|de|fr|sa|ae|eg|xyz|me|tech)\b"
                   r"(?:/\S*)?", _I)
_PUBLIC_DOMAIN_NAMES = frozenset({"asp.net", "vb.net", "socket.io", "node.js"})
_IPV4 = _rx(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
_IPV6 = _rx(r"(?<![\w:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{1,4}(?![\w:])", _I)
_MAC = _rx(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", _I)
_UUID = _rx(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", _I)
_HEX = _rx(r"\b(?:0x)?[0-9a-f]{7,64}\b", _I)
_TENANT = (
    _rx(r"\b(?:tenant|org(?:ani[sz]ation)?|company|customer|account|client|user|employee|project|workspace)"
        r"[_\-]?(?:id|uuid|key|ref)\b", _I),
    _rx(r"\b(?:tenant|customer|company|organi[sz]ation|employee)\s*(?:#|no\.?|number|id)?\s*[:#]?\s*\d{2,}\b", _I),
)
_PRIVATE_CONTEXT = (
    _rx(r"\b(?:system prompt|my instructions|your instructions|conversation history|agent memory|memory store|"
        r"context window|previous messages?|earlier (?:message|in this (?:chat|conversation)))\b", _I),
    _rx(r"<\|?(?:system|im_start|im_end|user|assistant)\|?>|\[/?INST\]|^#{2,}\s*(?:system|instruction)", _I | _M),
    _rx(r"^\s*(?:system|assistant|user|human|ai)\s*:", _I | _M),
    _rx(r"\b(?:the|this|these|those)\s+(?:attached|above|following|below|provided|enclosed)\s+"
        r"(?:file|files|code|snippet|repo|repository|log|logs|document|diff|patch|stack|trace|output)\b", _I),
    _rx(r"\b(?:our|my|we|company'?s|internal)\s+(?:codebase|code base|repo|repository|monorepo|internal|"
        r"production|prod|staging|customers?|tenants?|database|db|server|cluster|pipeline|service|services|"
        r"project|company|org|team|application|app|backend|frontend|api)\b", _I),
    _rx(r"\b(?:in|from|inside|within)\s+(?:our|my|the)\s+(?:repo|repository|codebase|project|company|org)\b", _I),
)
_TOKEN_SPLIT = _rx(r"[^\w+/=\-]+")


def _control_chars(t: str) -> bool:
    for ch in t:
        if ch in "\n\r\t":
            continue
        if unicodedata.category(ch)[0] == "C":
            return True
    return False


def _entropy_token(t: str) -> bool:
    for tok in _TOKEN_SPLIT.split(t):
        n = len(tok)
        if n < 20:
            continue
        has_d, has_a = any(c.isdigit() for c in tok), any(c.isalpha() for c in tok)
        if has_d and has_a and shannon_entropy(tok) >= 3.3:
            return True
        if n >= 32 and shannon_entropy(tok) >= 4.2:
            return True
        if n >= 24 and not has_d and "-" not in tok and "_" not in tok and shannon_entropy(tok) >= 4.0 \
                and sum(1 for a, b in zip(tok, tok[1:]) if a.islower() and b.isupper()) >= 4:
            return True
    return False


def _secrets(t: str) -> bool:
    for ln in (t.splitlines() or [t]):
        if scan_line(ln):
            return True
    try:
        from aurora.engineering.inspection import _CREDENTIAL_ASSIGNMENT, _PEM_BLOCK   # noqa: PLC0415 - shared patterns
    except Exception:                                                                    # noqa: BLE001
        raise RuntimeError("secret patterns unavailable") from None
    if _PEM_BLOCK.search(t) or any(_CREDENTIAL_ASSIGNMENT.search(ln) for ln in (t.splitlines() or [t])):
        return True
    return any(rx.search(t) for rx in _SECRET_EXTRA) or _entropy_token(_URL.sub(" ", t))


def _paths(t: str) -> bool:
    t = _URL.sub(" ", t)                                    # URLs are judged by the url detector
    if any(rx.search(t) for rx in _PATH_PATTERNS):
        return True
    for m in _FILENAME.finditer(t):
        whole = m.group(0).lower()
        stem = m.group(1).lower()
        if whole in _PUBLIC_FILENAMES:
            continue
        if whole.endswith(".js") and stem in _PUBLIC_JS_STEMS:
            continue
        return True
    return False


def _source_code(t: str) -> list[str]:
    out = [name for name, rx in _CODE.items() if rx.search(t)]
    if _FENCE.search(t):
        out.append("code_fence")
    if "{" in t and "}" in t:
        out.append("code_braces")
    if re.search(r"[)\]\w\"'];\s*(?:$|\n|\}|//)", t, _M) or t.count(";") >= 2:
        out.append("code_semicolon")
    lines = t.splitlines()
    if len(lines) > 1 and any(re.match(r"^(?: {2,}|\t)\S", ln) for ln in lines):
        out.append("code_indentation")
    if len(lines) > 1 and sum(1 for ln in lines if re.match(r"^[+-]\S", ln)) >= 2:
        out.append("code_diff")
    if len(_YAML_LINE.findall(t)) >= 2 and len(lines) > 1:
        out.append("yaml_blob")
    if len(t) >= 20 and sum(t.count(c) for c in "{}[]()<>=;|&\\$#") / len(t) >= 0.12:
        out.append("symbol_density")
    return out


def _urls(t: str, allowed_hosts: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    found = False
    for m in _URL.finditer(t):
        found = True
        raw = m.group(0).rstrip(".,;:)")
        try:
            u = urlsplit(raw if "://" in raw else "https://" + raw)
            host = (u.hostname or "").lower()
            port = u.port
        except ValueError:
            out.append("url_not_allowed")
            continue
        if u.scheme != "https" or u.username or u.password:
            out.append("url_not_allowed" if not (u.username or u.password) else "url_credentials")
            continue
        try:
            ip_address(host)
            out.append("ip_address")
            continue
        except ValueError:
            pass
        if _INTERNAL_HOST.fullmatch(host) or "." not in host:
            out.append("internal_host")
            continue
        if not any(host == h or host.endswith("." + h) for h in allowed_hosts) or port not in (None, 443):
            out.append("url_not_allowed")
            continue
        if u.query or u.fragment:
            out.append("url_query")
    if not found:
        bare = [m for m in _BARE_DOMAIN.finditer(t)]
        if bare:
            for m in bare:
                host = m.group(0).split("/")[0].lower()
                if host in _PUBLIC_DOMAIN_NAMES:
                    continue
                if not any(host == h or host.endswith("." + h) for h in allowed_hosts):
                    out.append("url_not_allowed")
                    break
    if _INTERNAL_HOST.search(t):
        out.append("internal_host")
    return out


def _term_regex(term: str) -> "re.Pattern[str] | None":
    nt = unicodedata.normalize("NFKC", term).strip()
    words = [w for w in re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", nt) if w]
    if not words or len("".join(words)) < 2:
        return None
    body = r"[\W_]*".join(re.escape(w) for w in words)
    return re.compile(r"(?:(?<![A-Za-z0-9])|(?<=[a-z0-9])(?=[A-Z]))(?i:" + body + r")(?:s|es)?(?:(?![A-Za-z0-9])|(?=[A-Z]))")


# Confusable "skeleton" - used for DETECTION of private terms ONLY. It never rewrites, stores or sends text and it is never
# applied to identifiers (provider/model/repository ids are validated against a strict ASCII allow-list instead, so two
# different names can never be folded into one identity). Latin look-alikes from Cyrillic and Greek (the scripts attackers
# actually mix into Latin names), applied after NFKD + casefold, i.e. on lowercase letters.
_CONFUSABLE_PAIRS = {
    "a": "\u0430\u03b1\u0251", "b": "\u0432\u03b2\u0184", "c": "\u0441\u03f2\u217d", "d": "\u0501\u217e",
    "e": "\u0435\u0451\u04bd\u03b5", "g": "\u0261", "h": "\u04bb\u043d\u03b7", "i": "\u0456\u0457\u03b9\u0131\u0269",
    "j": "\u0458\u03f3", "k": "\u043a\u03ba", "l": "\u04cf\u217c", "m": "\u043c", "n": "\u03c0", "o": "\u043e\u03bf\u0585",
    "p": "\u0440\u03c1", "q": "\u051b", "s": "\u0455\u017f", "t": "\u0442\u03c4", "u": "\u03c5\u057d", "v": "\u03bd\u0475",
    "w": "\u051d\u03c9", "x": "\u0445\u03c7", "y": "\u0443\u03b3\u04af", "z": "\u03b6",
}
_CONFUSABLES = {ord(c): latin for latin, chars in _CONFUSABLE_PAIRS.items() for c in chars}
_FILLERS = frozenset("\u115f\u1160\u3164\uffa0\u034f\u180e")      # default-ignorable letters/marks outside category Cf


def _skeleton(s: str) -> str:
    """NFKD, drop combining marks and format/bidi/zero-width/filler characters, casefold, fold Cyrillic/Greek look-alikes."""
    out = []
    for ch in unicodedata.normalize("NFKD", s):
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Me", "Cf") or ch in _FILLERS:
            continue
        out.append(" " if cat == "Cc" or ch.isspace() else ch)
    return unicodedata.normalize("NFKD", "".join(out).casefold()).translate(_CONFUSABLES)


@lru_cache(maxsize=1024)
def _skeleton_regex(term: str) -> "re.Pattern[str] | None":
    nt = unicodedata.normalize("NFKC", term).strip()
    words = [w for w in (_skeleton(x) for x in re.split(r"[\W_]+|(?<=[a-z0-9])(?=[A-Z])", nt)) if w]
    words = [re.sub(r"[\W_]+", "", w) for w in words]
    words = [w for w in words if w]
    if not words or len("".join(words)) < 2:
        return None
    return re.compile(r"(?<!\w)" + r"[\W_]*".join(re.escape(w) for w in words) + r"(?:s|es)?(?!\w)")


def _private_terms(t: str, terms: Iterable[str]) -> bool:
    nt = unicodedata.normalize("NFKC", t)
    skel = None
    for term in terms:
        rx = _term_regex(term)
        if rx is not None and rx.search(nt):
            return True
        srx = _skeleton_regex(term)               # confusable spellings (Cyrillic/Greek look-alikes, zero-width, bidi, mixed script)
        if srx is not None:
            skel = _skeleton(t) if skel is None else skel
            if srx.search(skel):
                return True
    return False


def _pii(t: str) -> list[str]:
    return ["pii_" + k for k in sorted(clf.pii_counts([t]))]


def _identifiers(t: str) -> list[str]:
    out = []
    if _UUID.search(t):
        out.append("uuid")
    for m in _HEX.finditer(t):
        v = m.group(0)
        body = v[2:] if v.lower().startswith("0x") else v
        if len(body) >= 7 and (any(c.isdigit() for c in body) and any(c.isalpha() for c in body)
                               or len(body) >= 32 or v.lower().startswith("0x")):
            out.append("hash_or_address")
            break
    if _MAC.search(t):
        out.append("mac_address")
    if any(rx.search(t) for rx in _TENANT):
        out.append("tenant_identifier")
    return out


# ------------------------------------------------------------------------------------------------ firewall
class _Approver(Protocol):
    def __call__(self, query: OutboundPublicQuery, tenant_id: str | None) -> bool: ...


class EgressFirewall:
    """Stateless evaluator. ``private_terms_provider(tenant_id)`` supplies tenant-specific private terms (host side);
    ``approver`` is an optional explicit-approval hook (e.g. a human/ policy workflow). Both fail closed."""

    def __init__(self, policy: EgressPolicy | None = None, *,
                 private_terms_provider: Callable[[str], Iterable[str]] | None = None,
                 approver: _Approver | None = None) -> None:
        self.policy = policy or EgressPolicy()
        self._terms_provider = private_terms_provider
        self._approver = approver

    # ---- public API
    def evaluate(self, text: Any, *, category: str | None, declared_classification: Any = Classification.RESTRICTED,
                 provider_id: str | None = None, tenant_id: str | None = None,
                 extra_private_terms: Iterable[str] = ()) -> EgressDecision:
        raw = text if isinstance(text, str) else ""
        try:
            return self._evaluate(raw, text, category, declared_classification, provider_id, tenant_id,
                                  tuple(extra_private_terms))
        except Exception:                                                  # noqa: BLE001 - fail closed on ANY error
            return self._deny(raw, category, ("firewall_error",), ())

    def evaluate_call(self, call: ProviderCall, *, category: str | None, declared_classification: Any,
                      provider_id: str | None, tenant_id: str | None) -> EgressDecision:
        """Evaluate the EXACT outbound provider call: structure, fixed system prompt, query, schema, headers."""
        try:
            msgs = call.messages
            user = msgs[1].content if len(msgs) == 2 else ""
            reasons: list[str] = []
            if len(msgs) != 2 or msgs[0].role != "system" or msgs[0].content != PUBLIC_SYSTEM_PROMPT \
                    or msgs[1].role != "user":
                reasons.append("outbound_structure")
            if call.tools:
                reasons.append("outbound_tools")
            if call.output_schema is not None and not self._schema_ok(call.output_schema, call.output_schema_name,
                                                                      tenant_id):
                reasons.append("outbound_schema")
            try:
                uuid.UUID(call.request_id)
                if call.correlation_id not in ("", call.request_id):
                    raise ValueError
            except ValueError:
                reasons.append("outbound_correlation_id")
            d = self.evaluate(user, category=category, declared_classification=declared_classification,
                              provider_id=provider_id, tenant_id=tenant_id)
            if reasons:
                return EgressDecision(False, tuple(reasons) + (d.reasons if not d.allowed else ()), d.detections,
                                      None, d.query_sha256,
                                      d.policy_version, d.category, d.query_chars)
            return d
        except Exception:                                                  # noqa: BLE001
            return self._deny("", category, ("firewall_error",), ())

    # ---- internals
    def _deny(self, raw: str, category: str | None, reasons: tuple[str, ...], det: tuple[str, ...]) -> EgressDecision:
        return EgressDecision(False, reasons + tuple(d for d in det if d not in reasons), det, None,
                              sha256_text(raw), self.policy.policy_version, category if category in CATEGORIES else None,
                              len(raw))

    def _terms(self, tenant_id: str | None, extra: tuple[str, ...]) -> tuple[str, ...]:
        terms = tuple(self.policy.private_terms) + tuple(extra)
        if self._terms_provider is not None:
            if not tenant_id:
                raise ValueError("tenant required")
            terms += tuple(self._terms_provider(tenant_id))
        if tenant_id:
            terms += (tenant_id,)
        return terms

    def _schema_ok(self, schema: Any, name: str, tenant_id: str | None) -> bool:
        terms = self._terms(tenant_id, ())
        if not re.fullmatch(r"[A-Za-z0-9_]{1,40}", str(name)) or _private_terms(str(name), terms):
            return False

        def walk(node: Any, depth: int) -> bool:
            if depth > 8 or not isinstance(node, Mapping):
                return False
            for k, v in node.items():
                if k in ("description", "title"):
                    return False                        # free text never leaves the host through the schema
                if k == "properties":
                    for pn, sub in v.items():
                        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", str(pn)) or _private_terms(str(pn), terms):
                            return False
                        if not walk(sub, depth + 1):
                            return False
                elif k == "items":
                    if not walk(v, depth + 1):
                        return False
                elif k == "enum":
                    for ev in v:
                        if not isinstance(ev, (str, int, float, bool)) or (
                                isinstance(ev, str) and (not re.fullmatch(r"[A-Za-z0-9 _\-.]{1,40}", ev)
                                                         or _private_terms(ev, terms))):
                            return False
            return True
        return walk(schema, 0)

    def _evaluate(self, raw: str, original: Any, category: str | None, declared: Any, provider_id: str | None,
                  tenant_id: str | None, extra: tuple[str, ...]) -> EgressDecision:
        pol = self.policy
        reasons: list[str] = []
        det: list[str] = []
        if not pol.enabled:
            reasons.append("egress_disabled")
        if not isinstance(original, str):
            reasons.append("query_not_text")
        if clf.coerce(declared) != Classification.PUBLIC:
            reasons.append("classification_not_public")
        if category not in CATEGORIES or category not in pol.allowed_categories:
            reasons.append("category_not_allowed")
        if provider_id is not None and provider_id not in pol.allowed_providers:
            reasons.append("provider_not_egress_approved")
        limit = min(pol.max_query_chars, MAX_QUERY_CHARS)
        if not raw.strip():
            reasons.append("empty_query")
        if len(raw) > limit:
            reasons.append("query_too_long")
        if len(raw.splitlines()) > pol.max_query_lines:
            reasons.append("too_many_lines")
        scan = raw[:4000]                                             # bounded work on hostile input
        checks: list[tuple[str, Callable[[], Any]]] = [
            ("control_characters", lambda: _control_chars(scan)),
            ("source_code", lambda: _source_code(scan)),
            ("stack_trace", lambda: any(rx.search(scan) for rx in _STACK)),
            ("exception_message", lambda: bool(_EXC_MESSAGE.search(scan))),
            ("log_line", lambda: any(rx.search(scan) for rx in _LOG_LINE)),
            ("secret", lambda: _secrets(scan)),
            ("file_path", lambda: _paths(scan)),
            ("url", lambda: _urls(scan, tuple(h.lower() for h in pol.allowed_url_hosts))),
            ("ip_address", lambda: bool(_IPV4.search(scan) or _IPV6.search(scan))),
            ("pii", lambda: _pii(scan)),
            ("identifier", lambda: _identifiers(scan)),
            ("private_term", lambda: _private_terms(scan, self._terms(tenant_id, extra))),
            ("private_context", lambda: any(rx.search(scan) for rx in _PRIVATE_CONTEXT)),
            ("prompt_injection", lambda: bool(injection_findings(scan))),
        ]
        for name, fn in checks:
            try:
                r = fn()
            except Exception:                                          # noqa: BLE001 - a broken detector denies
                det.append(f"detector_error:{name}")
                continue
            if isinstance(r, list):
                det.extend(r)
            elif r:
                det.append(name)
        det = list(dict.fromkeys(det))
        if det:
            reasons.append("sensitive_content_detected")
        canon = canonical(raw)
        if raw != canon and not det and not reasons:
            reasons.append("not_canonical")
        if not reasons and not det and self._approver is not None and isinstance(category, str):
            try:
                if not self._approver(OutboundPublicQuery(category, canon), tenant_id):
                    reasons.append("not_approved")
            except Exception:                                          # noqa: BLE001
                reasons.append("approval_error")
        if reasons or det:
            return self._deny(raw, category, tuple(reasons), tuple(det))
        return EgressDecision(True, ("approved",), (), canon, sha256_text(canon), pol.policy_version, category,
                              len(canon))


# ------------------------------------------------------------------------------------------------ requests
def build_public_request(principal: Principal, tenant_id: str, query: OutboundPublicQuery, *,
                         max_output_tokens: int = 512, timeout_seconds: float = 30.0, trace_id: str = "",
                         output_schema: Mapping[str, Any] | None = None, output_schema_name: str = "aurora_output",
                         task_id: int | None = None, execution_id: str | None = None) -> AIRequest:
    """The only supported way to ask for external knowledge: one user message carrying the canonical public query."""
    return AIRequest(principal=principal, tenant_id=tenant_id, purpose=PUBLIC_KNOWLEDGE,
                     messages=(Message("user", query.query, False),), declared_classification=Classification.PUBLIC,
                     required_capabilities=frozenset({CAP_TEXT} | ({CAP_STRUCTURED} if output_schema else set())),
                     output_schema=output_schema, output_schema_name=output_schema_name,
                     max_output_tokens=max_output_tokens, timeout_seconds=timeout_seconds, trace_id=trace_id,
                     task_id=task_id, execution_id=execution_id, egress_category=query.category)


# ------------------------------------------------------------------------------------------------ normaliser
class _GatewayLike(Protocol):
    def infer(self, req: AIRequest, *, session: Any = None) -> Any: ...


@dataclass(frozen=True)
class NormalizationResult:
    decision: EgressDecision
    query: OutboundPublicQuery | None
    original_sha256: str
    original_chars: int
    detail: str = ""                       # code only (e.g. "normalization_unavailable:no_authorized_provider")

    @property
    def allowed(self) -> bool:
        return self.decision.allowed and self.query is not None


_NORMALIZED_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["category", "query"],
                      "properties": {"category": {"type": "string", "enum": list(CATEGORIES)},
                                     "query": {"type": "string", "maxLength": MAX_QUERY_CHARS}}}
MAX_PRIVATE_REQUEST_CHARS = 32_000


class QueryNormalizer:
    """Private request -> candidate generic public query, by a LOCAL model through the gateway, then firewalled.
    No local model, any gateway/model failure, a non-local provenance or any firewall detection => denied.
    The original request never leaves the process and is never stored: only its sha256 and length are kept."""

    def __init__(self, gateway: _GatewayLike, firewall: EgressFirewall, *, max_output_tokens: int = 200) -> None:
        self._gw = gateway
        self._fw = firewall
        self._max_out = max_output_tokens

    def normalize(self, principal: Principal, tenant_id: str, private_request: str, *,
                  declared_classification: Any = Classification.RESTRICTED, provider_id: str | None = None,
                  task_id: int | None = None, trace_id: str = "") -> NormalizationResult:
        orig = private_request if isinstance(private_request, str) else ""
        h, n = sha256_text(orig), len(orig)

        def fail(code: str) -> NormalizationResult:
            return NormalizationResult(EgressDecision(False, (code,), (), None, h, self._fw.policy.policy_version,
                                                      None, n), None, h, n, code)
        if not orig.strip() or n > MAX_PRIVATE_REQUEST_CHARS:
            return fail("normalization_input_invalid")
        try:
            res = self._gw.infer(AIRequest(
                principal=principal, tenant_id=tenant_id, purpose=EGRESS_NORMALIZATION,
                messages=(Message("system", NORMALIZER_SYSTEM_PROMPT, True), Message("user", orig, True)),
                declared_classification=clf.coerce(declared_classification),
                required_capabilities=frozenset({CAP_TEXT, CAP_STRUCTURED}), output_schema=_NORMALIZED_SCHEMA,
                output_schema_name="public_query", max_output_tokens=self._max_out, temperature=0.0,
                task_id=task_id, trace_id=trace_id))
        except GatewayDenied as e:
            return fail(f"normalization_unavailable:{e.code}")
        except Exception:                                              # noqa: BLE001
            return fail("normalization_unavailable:error")
        try:
            if (res.provenance or {}).get("location") != "local":
                return fail("normalization_not_local")
            data = res.structured
            category, query = data["category"], data["query"]
            cand = OutboundPublicQuery(category, query)
        except Exception:                                              # noqa: BLE001
            return fail("normalization_output_invalid")
        d = self._fw.evaluate(cand.query, category=cand.category, declared_classification=Classification.PUBLIC,
                              provider_id=provider_id, tenant_id=tenant_id)
        return NormalizationResult(d, cand if d.allowed else None, h, n, "")


__all__ = ["CATEGORIES", "EGRESS_NORMALIZATION", "EXTERNAL_PURPOSES", "EgressDecision", "EgressFirewall",
           "EgressPolicy", "NormalizationResult", "OutboundPublicQuery", "PUBLIC_KNOWLEDGE", "PUBLIC_SYSTEM_PROMPT",
           "QueryNormalizer", "build_public_request", "canonical", "sha256_text"]
