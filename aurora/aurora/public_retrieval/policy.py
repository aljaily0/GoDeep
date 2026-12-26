"""Retrieval policy (frozen, admin-managed) and the stable denial type.

The host application builds a ``RetrievalPolicy`` from its admin-managed allowlist; tenant-level restrictions are
expressed by passing a different (narrower) policy. Nothing here performs I/O.
"""
from __future__ import annotations

import ipaddress
import posixpath
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote

SourceKind = Literal["docs", "registry", "repository", "standard"]
SOURCE_KINDS: tuple[str, ...] = ("docs", "registry", "repository", "standard")

CODES = ("retrieval_disabled", "scheme_not_allowed", "host_not_allowed", "address_not_public", "redirect_not_allowed",
         "too_many_redirects", "content_type_not_allowed", "too_large", "tls_error", "timeout", "fetch_failed",
         "license_rejected")

DEFAULT_CONTENT_TYPES = ("text/html", "text/plain", "text/markdown", "application/json")
GENERIC_USER_AGENT = "AURORA-PublicKnowledgeRetriever/1 (+public-documentation-lookup)"
_HOST_RE = re.compile(r"^(?:\*\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class RetrievalDenied(Exception):
    """Raised for every refusal/failure; ``code`` is one of ``CODES`` (stable, safe to show to users)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.detail = detail


def host_is_ip_like(host: str) -> bool:
    """True for anything that could be an IP literal in any notation (dotted/decimal/octal/hex/IPv6)."""
    h = host.strip("[]").lower()
    if not h or ":" in h:
        return True
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    # decimal / octal / hex / mixed dotted forms: every label is numeric-looking, so the last label is too
    last = h.rsplit(".", 1)[-1]
    return bool(re.fullmatch(r"(?:0x[0-9a-f]*|[0-9]+)", last))


@dataclass(frozen=True)
class SourceEntry:
    """One allowlisted public source. ``host`` is an exact lowercase ASCII (IDNA/punycode) host, or an explicit
    ``*.example.org`` wildcard (subdomains only, never the apex). ``path_prefixes`` (optional) restrict paths, matched
    on whole path segments. ``ports`` lists extra permitted ports (443 is always implied).
    ``license_hint`` is an ADMIN-ASSERTED SPDX id used only when no license can be detected in the content."""
    kind: SourceKind
    host: str
    path_prefixes: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()
    license_hint: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in SOURCE_KINDS:
            raise ValueError(f"unknown source kind: {self.kind!r}")
        host = self.host
        if host != host.lower() or not _HOST_RE.fullmatch(host) or host_is_ip_like(host.removeprefix("*.")):
            raise ValueError(f"invalid allowlist host: {host!r}")
        for p in self.path_prefixes:
            if not p.startswith("/") or ".." in p or "\\" in p:
                raise ValueError(f"invalid path prefix: {p!r}")
        for port in self.ports:
            if not 1 <= int(port) <= 65535:
                raise ValueError(f"invalid port: {port!r}")

    def matches_host(self, host: str) -> bool:
        if self.host.startswith("*."):
            suffix = self.host[1:]                       # ".example.org"
            return host.endswith(suffix) and len(host) > len(suffix)
        return host == self.host

    def matches_path(self, path: str) -> bool:
        if not self.path_prefixes:
            return True
        decoded = unquote(path)
        if any(seg in ("..", ".") for seg in decoded.split("/")) or "\\" in decoded:
            return False
        norm = posixpath.normpath(decoded) if decoded else "/"
        for prefix in self.path_prefixes:
            bare = prefix.rstrip("/") or "/"
            if prefix.endswith("/"):
                if norm.startswith(prefix) or norm == bare:
                    return True
            elif norm == prefix or norm.startswith(prefix + "/"):
                return True
        return False

    def matches_port(self, port: int) -> bool:
        return port == 443 or port in self.ports


@dataclass(frozen=True)
class RetrievalPolicy:
    enabled: bool = False
    sources: tuple[SourceEntry, ...] = ()
    allowed_content_types: tuple[str, ...] = DEFAULT_CONTENT_TYPES    # archives/binaries are not allowed by default
    max_bytes: int = 2 * 1024 * 1024          # wire bytes AND decoded bytes
    connect_timeout: float = 5.0
    read_timeout: float = 10.0
    total_timeout: float = 20.0
    max_redirects: int = 3
    user_agent: str = GENERIC_USER_AGENT      # generic: never carries tenant / user data

    def __post_init__(self) -> None:
        if self.max_bytes <= 0 or self.max_redirects < 0:
            raise ValueError("invalid limits")
        object.__setattr__(self, "allowed_content_types", tuple(t.lower() for t in self.allowed_content_types))

    def match(self, host: str, port: int, path: str) -> SourceEntry | None:
        for entry in self.sources:
            if entry.matches_host(host) and entry.matches_port(port) and entry.matches_path(path):
                return entry
        return None
