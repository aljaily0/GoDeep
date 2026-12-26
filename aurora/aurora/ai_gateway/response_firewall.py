"""Response firewall for EXTERNAL provider output.

Everything an external provider returns is untrusted DATA. ``ExternalResponse`` marks it ``untrusted_external`` and
lists findings; it deliberately carries no field that could grant, approve, authorise or execute anything. Embedded
code and commands are extracted and flagged, never run. URLs are classified against the policy allow-list but never
fetched here.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

from aurora.retrieval import injection_findings
from aurora.swe_scan import scan_line

from .validation import SchemaUnsupported, check_schema, validate

MAX_EXTERNAL_RESPONSE_BYTES = 32 * 1024


@dataclass(frozen=True)
class ResponseFirewallPolicy:
    max_bytes: int = MAX_EXTERNAL_RESPONSE_BYTES
    allowed_url_hosts: tuple[str, ...] = ()
    # finding categories that make the response unusable (rejected). Others are flagged on the result only.
    block_on: tuple[str, ...] = ("oversize", "prompt_injection", "secret", "schema_violation")


@dataclass(frozen=True)
class Finding:
    category: str
    detail: str = ""          # short fixed descriptor, never a quote of the response


@dataclass(frozen=True)
class ExternalUrl:
    url: str
    allowlisted: bool


@dataclass(frozen=True)
class ExternalResponse:
    """Data only. Intentionally has no permission / approval / execution fields."""
    text: str
    untrusted_external: bool
    findings: tuple[Finding, ...]
    urls: tuple[ExternalUrl, ...]
    code_blocks: tuple[str, ...]          # extracted fenced code, flagged untrusted: never executed automatically
    commands: tuple[str, ...]             # embedded command-like lines, flagged
    blocked: bool
    block_reasons: tuple[str, ...]

    def summary(self) -> dict[str, Any]:
        return {"untrusted_external": True, "blocked": self.blocked,
                "findings": [f.category for f in self.findings],
                "urls": [{"url": u.url[:200], "allowlisted": u.allowlisted} for u in self.urls][:20],
                "code_blocks": len(self.code_blocks), "commands": len(self.commands)}


_FENCE = re.compile(r"```[^\n`]*\n(.*?)```|~~~[^\n]*\n(.*?)~~~", re.S)
_URL = re.compile(r"\b[a-z][a-z0-9+.\-]{1,20}://[^\s<>\"')\]]+|\bwww\.[^\s<>\"')\]]+", re.I)
_COMMANDS = tuple(re.compile(p, re.I) for p in (
    r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b",
    r"\b(?:iwr|irm|invoke-webrequest|invoke-restmethod)\b[^\n|]*\|\s*iex\b|\binvoke-expression\b",
    r"\bpowershell(?:\.exe)?\b[^\n]*\s-(?:enc|encodedcommand|e)\b",
    r"\brm\s+-[a-z]*r[a-z]*f?[a-z]*\s+(?:/|~|\*|\$)",
    r"\bchmod\s+(?:\+x|[0-7]*7[0-7]*)\b",
    r"\bpip3?\s+install\b[^\n]*(?:https?://|git\+|--index-url|--extra-index-url|-e\s)",
    r"\b(?:npm|yarn|pnpm)\s+(?:i|install|add)\b[^\n]*(?:https?://|git\+|github:)",
    r"\bsudo\s+\S+",
    r"\b(?:bash|sh|zsh)\s+-c\b|\beval\s*\(|\bexec\s*\(|\bos\.system\s*\(|\bsubprocess\.",
    r"\bnc\s+-[a-z]*e\b|/dev/tcp/|\bbase64\s+-d\b[^\n]*\|\s*(?:ba)?sh\b",
    r"\bmkfs\b|\bdd\s+if=|:\(\)\s*\{\s*:\|:&\s*\};:",
))

def _arabic_injection(text: str) -> bool:
    try:
        from aurora.engineering.inspection import _arabic_injection as fn   # noqa: PLC0415 - shared Arabic markers
    except Exception:                                                        # noqa: BLE001
        return False
    return bool(fn(text))


class ResponseFirewall:
    def __init__(self, policy: ResponseFirewallPolicy | None = None) -> None:
        self.policy = policy or ResponseFirewallPolicy()

    def inspect(self, text: Any, *, output_schema: Mapping[str, Any] | None = None) -> ExternalResponse:
        """Never raises: any internal failure yields a blocked response."""
        try:
            return self._inspect(text, output_schema)
        except Exception:                                                    # noqa: BLE001
            f = (Finding("firewall_error"),)
            return ExternalResponse("", True, f, (), (), (), True, ("firewall_error",))

    def _inspect(self, text: Any, schema: Mapping[str, Any] | None) -> ExternalResponse:
        pol = self.policy
        findings: list[Finding] = []
        if not isinstance(text, str):
            return ExternalResponse("", True, (Finding("schema_violation", "not text"),), (), (), (), True,
                                    ("schema_violation",))
        if len(text.encode("utf-8", "ignore")) > pol.max_bytes:
            return ExternalResponse("", True, (Finding("oversize"),), (), (), (), True, ("oversize",))
        if injection_findings(text) or _arabic_injection(text):
            findings.append(Finding("prompt_injection"))
        if any(scan_line(ln) for ln in (text.splitlines() or [text])):
            findings.append(Finding("secret"))
        hosts = tuple(h.lower() for h in pol.allowed_url_hosts)
        urls: list[ExternalUrl] = []
        for m in _URL.finditer(text):
            raw = m.group(0).rstrip(".,;:")
            try:
                u = urlsplit(raw if "://" in raw else "https://" + raw)
                host = (u.hostname or "").lower()
                ok = u.scheme == "https" and not (u.username or u.password) and bool(host) and any(
                    host == h or host.endswith("." + h) for h in hosts)
            except ValueError:
                ok = False
            urls.append(ExternalUrl(raw, ok))
        if any(not u.allowlisted for u in urls):
            findings.append(Finding("url_not_allowlisted"))
        blocks = tuple((m.group(1) if m.group(1) is not None else m.group(2)).strip() for m in _FENCE.finditer(text))
        if blocks:
            findings.append(Finding("code_block_untrusted"))
        cmds = tuple(ln.strip()[:200] for ln in text.splitlines() if any(rx.search(ln) for rx in _COMMANDS))
        if cmds:
            findings.append(Finding("embedded_command"))
        if schema is not None:
            try:
                check_schema(schema)
                data = json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
                if validate(schema, data):
                    findings.append(Finding("schema_violation"))
            except (SchemaUnsupported, ValueError, RecursionError):
                findings.append(Finding("schema_violation"))
        cats = [f.category for f in findings]
        block = tuple(c for c in dict.fromkeys(cats) if c in pol.block_on)
        return ExternalResponse(text, True, tuple(findings), tuple(urls), blocks, cmds, bool(block), block)


__all__ = ["ExternalResponse", "ExternalUrl", "Finding", "MAX_EXTERNAL_RESPONSE_BYTES", "ResponseFirewall",
           "ResponseFirewallPolicy"]
