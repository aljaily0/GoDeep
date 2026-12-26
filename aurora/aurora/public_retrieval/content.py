"""Content handling for retrieved (UNTRUSTED) bytes: decode, HTML -> text, code-block extraction, sanitization,
prompt-injection and secret findings. Nothing here executes, writes or evaluates anything."""
from __future__ import annotations

import codecs
import hashlib
import re
from dataclasses import dataclass
from html.parser import HTMLParser

from aurora.engineering.inspection import WITHHELD_TEXT, sanitize_text
from aurora.retrieval import injection_findings
from aurora.swe_scan import scan_line

from .policy import RetrievalDenied

_BINARY_MAGIC = (b"\x1f\x8b", b"PK\x03\x04", b"\x7fELF", b"MZ", b"%PDF", b"\x89PNG", b"Rar!", b"7z\xbc\xaf", b"BZh")
_SKIP = {"script", "style", "noscript", "template", "svg", "iframe", "object", "embed"}
_BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "section", "article",
          "blockquote", "pre", "hr", "dt", "dd", "header", "footer", "nav"}
_FENCE = re.compile(r"^```[ \t]*([A-Za-z0-9_+.\-]*)[^\n]*\n(.*?)^```[ \t]*$", re.S | re.M)
_LANG_CLASS = re.compile(r"(?:language|lang|highlight-|brush:\s*)[-_ ]?([A-Za-z0-9_+#]+)")
MAX_CODE_BLOCKS = 50
MAX_FINDINGS = 50


@dataclass(frozen=True)
class CodeBlock:
    """A code snippet extracted from retrieved content. UNTRUSTED: never executed, never written to disk by this package."""
    language: str
    text: str                  # sanitized
    sha256: str
    untrusted: bool = True
    executable: bool = False
    withheld: bool = False

    def to_dict(self) -> dict:
        return {"language": self.language, "text": self.text, "sha256": self.sha256, "untrusted": True,
                "executable": False, "withheld": self.withheld}


def decode_body(body: bytes, content_type: str) -> str:
    head = body[:8]
    if any(head.startswith(m) for m in _BINARY_MAGIC):
        raise RetrievalDenied("content_type_not_allowed", "binary content behind a text content-type")
    charset = "utf-8"
    for part in content_type.split(";")[1:]:
        k, _, v = part.partition("=")
        if k.strip().lower() == "charset":
            charset = v.strip().strip("\"'").lower() or "utf-8"
    try:
        codecs.lookup(charset)
    except LookupError as exc:
        raise RetrievalDenied("content_type_not_allowed", "unsupported charset") from exc
    if codecs.lookup(charset).name in ("utf-7", "punycode", "idna") or "rot" in charset:
        raise RetrievalDenied("content_type_not_allowed", "unsupported charset")
    return body.decode(charset, errors="replace").replace("\x00", "")


class _Extractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.blocks: list[tuple[str, str]] = []
        self._skip = 0
        self._pre: list[str] | None = None
        self._lang = ""

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in _SKIP:
            self._skip += 1
        if tag in _BLOCK:
            self.out.append("\n")
        cls = " ".join(v or "" for k, v in attrs if k == "class")
        m = _LANG_CLASS.search(cls)
        if tag == "pre":
            self._pre, self._lang = [], (m.group(1) if m else "")
        elif tag == "code" and self._pre is not None and m and not self._lang:
            self._lang = m.group(1)

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP and self._skip:
            self._skip -= 1
        if tag == "pre" and self._pre is not None:
            code = "".join(self._pre).strip("\n")
            if code.strip() and len(self.blocks) < MAX_CODE_BLOCKS:
                self.blocks.append((self._lang.lower(), code))
            self._pre = None
        if tag in _BLOCK:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self.out.append(data)
        if self._pre is not None:
            self._pre.append(data)


def html_to_text(html: str) -> tuple[str, list[tuple[str, str]]]:
    p = _Extractor()
    try:
        p.feed(html)
        p.close()
    except Exception:                       # malformed markup: fall back to tag stripping, never fail open
        return re.sub(r"<[^>]*>", " ", html), []
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.out))
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip(), p.blocks


def markdown_blocks(text: str) -> list[tuple[str, str]]:
    return [(m.group(1).lower(), m.group(2).rstrip("\n")) for m in _FENCE.finditer(text)][:MAX_CODE_BLOCKS]


def sanitize_paragraphs(text: str) -> tuple[str, dict]:
    """sanitize_text per paragraph so one injected paragraph does not withhold the whole page."""
    out: list[str] = []
    totals = {"secret_lines": 0, "pii": {}, "withheld_paragraphs": 0}
    for para in re.split(r"\n\s*\n", text):
        clean, info = sanitize_text(para)
        out.append(clean)
        totals["secret_lines"] += info.get("secret_lines", 0)
        if info.get("withheld"):
            totals["withheld_paragraphs"] += 1
        for k, v in (info.get("pii") or {}).items():
            totals["pii"][k] = totals["pii"].get(k, 0) + v if isinstance(v, int) else v
    return "\n\n".join(out), totals


def secret_findings(text: str) -> list[dict]:
    """Rule names + line numbers only; never the matched value."""
    found: list[dict] = []
    for n, line in enumerate(text.split("\n"), 1):
        for rule in scan_line(line):
            found.append({"rule": rule, "line": n})
            if len(found) >= MAX_FINDINGS:
                return found
    return found


def injection_report(text: str) -> list[str]:
    return [p[:80] for p in injection_findings(text)][:MAX_FINDINGS]


@dataclass(frozen=True)
class Analysis:
    text: str                                  # sanitized, safe for model consumption
    code_blocks: tuple[CodeBlock, ...]
    injection_findings: tuple[str, ...]
    injection_flagged: bool
    secret_findings: tuple[dict, ...]
    sanitization: dict


def analyse(body: bytes, content_type: str) -> Analysis:
    media = content_type.split(";", 1)[0].strip().lower()
    decoded = decode_body(body, content_type)
    if media == "text/html":
        plain, blocks = html_to_text(decoded)
    else:
        plain, blocks = decoded, markdown_blocks(decoded) if media in ("text/markdown", "text/plain") else []
    inj = injection_report(plain) + [b for _, code in blocks for b in injection_report(code)]
    secrets = secret_findings(plain) + [f for _, code in blocks for f in secret_findings(code)]
    clean, info = sanitize_paragraphs(plain)
    cbs: list[CodeBlock] = []
    for lang, code in blocks:
        c, cinfo = sanitize_text(code)
        cbs.append(CodeBlock(language=lang[:30], text=c, sha256=hashlib.sha256(code.encode("utf-8")).hexdigest(),
                             withheld=c == WITHHELD_TEXT))
    flagged = bool(inj) or info["withheld_paragraphs"] > 0 or any(b.withheld for b in cbs)
    return Analysis(text=clean, code_blocks=tuple(cbs), injection_findings=tuple(inj[:MAX_FINDINGS]),
                    injection_flagged=flagged, secret_findings=tuple(secrets[:MAX_FINDINGS]), sanitization=info)
