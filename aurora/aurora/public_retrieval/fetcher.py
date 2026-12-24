"""``PublicKnowledgeRetriever``: policy + safe fetch + content analysis + license evaluation + provenance.

The result is an inert record: ``executable`` is always False and nothing here writes retrieved content to disk,
imports it, or runs it."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Literal

from . import content as _content
from .license import DEFAULT_LICENSE_POLICY, LicenseEvaluation, LicensePolicy, detect_licenses
from .net import Resolver, SafeFetcher, Transport
from .policy import RetrievalDenied, RetrievalPolicy

Purpose = Literal["documentation", "code_reference"]


@dataclass(frozen=True)
class RetrievedDocument:
    requested_url: str
    final_url: str
    redirects: tuple[str, ...]
    resolved_ip: str
    tls_verified: bool
    retrieved_at: datetime                 # UTC
    content_type: str
    size: int                              # decoded bytes
    sha256: str                            # digest of the RAW wire bytes (integrity); text below is sanitized
    source_kind: str
    purpose: str
    license: LicenseEvaluation
    injection_findings: tuple[str, ...]
    injection_flagged: bool
    secret_findings: tuple[dict, ...]
    text: str                              # sanitized, UNTRUSTED data for model consumption
    code_blocks: tuple[_content.CodeBlock, ...]
    trust: str = field(default="untrusted", init=False)
    executable: bool = field(default=False, init=False)       # always False

    def provenance(self) -> dict:
        """JSON-safe provenance record (no body) for audit/evidence storage."""
        return {"requested_url": self.requested_url, "final_url": self.final_url, "redirects": list(self.redirects),
                "resolved_ip": self.resolved_ip, "tls_verified": self.tls_verified,
                "retrieved_at": self.retrieved_at.isoformat(), "content_type": self.content_type, "size": self.size,
                "sha256": self.sha256, "source_kind": self.source_kind, "purpose": self.purpose,
                "license": self.license.to_dict(), "injection_findings": list(self.injection_findings),
                "injection_flagged": self.injection_flagged, "secret_findings": list(self.secret_findings),
                "code_blocks": [{"language": b.language, "sha256": b.sha256, "untrusted": True, "executable": False}
                                for b in self.code_blocks],
                "trust": "untrusted", "executable": False}


class PublicKnowledgeRetriever:
    def __init__(self, policy: RetrievalPolicy, *, license_policy: LicensePolicy = DEFAULT_LICENSE_POLICY,
                 resolver: Resolver | None = None, transport: Transport | None = None,
                 now: Callable[[], datetime] | None = None) -> None:
        self.policy = policy
        self.license_policy = license_policy
        self._fetcher = SafeFetcher(policy, resolver=resolver, transport=transport)
        self._now = now or (lambda: datetime.now(timezone.utc))

    def fetch(self, url: str, *, purpose: Purpose = "documentation", license_hint: str | None = None,
              max_bytes: int | None = None) -> RetrievedDocument:
        if purpose not in ("documentation", "code_reference"):
            raise ValueError("purpose must be 'documentation' or 'code_reference'")
        res = self._fetcher.fetch(url, max_bytes=max_bytes)
        ctype = res.headers.get("content-type", "")
        analysis = _content.analyse(res.body, ctype)
        evaluation = self.evaluate_license(res.body, ctype, res.entry.license_hint, license_hint)
        if purpose == "code_reference" and evaluation.incorporation == "reject":
            raise RetrievalDenied("license_rejected", "; ".join(evaluation.reasons)[:200])
        return RetrievedDocument(
            requested_url=url, final_url=res.final_url, redirects=tuple(res.redirects), resolved_ip=res.resolved_ip,
            tls_verified=res.tls_verified, retrieved_at=self._now(), content_type=ctype.split(";", 1)[0].strip().lower(),
            size=len(res.body), sha256=res.raw_sha256, source_kind=res.entry.kind, purpose=purpose, license=evaluation,
            injection_findings=analysis.injection_findings, injection_flagged=analysis.injection_flagged,
            secret_findings=analysis.secret_findings, text=analysis.text, code_blocks=analysis.code_blocks)

    def evaluate_license(self, body: bytes, content_type: str, admin_hint: str | None,
                         caller_hint: str | None = None) -> LicenseEvaluation:
        try:
            text = _content.decode_body(body, content_type)
        except RetrievalDenied:
            text = ""
        detected = detect_licenses(text)
        if detected:
            return self.license_policy.evaluate(detected, source="detected")
        if caller_hint:
            return self.license_policy.evaluate([caller_hint], source="registry_metadata")
        if admin_hint:
            return self.license_policy.evaluate([admin_hint], source="admin_asserted")
        return self.license_policy.evaluate([], source="none")

    @staticmethod
    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()
