"""Metadata-only registry lookups (PyPI JSON, npm) on top of the retriever. No distribution/tarball is ever downloaded
and all returned URLs are untrusted strings (never fetched here). The registry hosts must be on the policy allowlist."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import quote

from .fetcher import PublicKnowledgeRetriever
from .license import DEFAULT_LICENSE_POLICY, LicenseEvaluation, LicensePolicy
from .net import validate_url
from .policy import RetrievalDenied

_PYPI_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,212}[A-Za-z0-9])?$")
_NPM_NAME = re.compile(r"^(?:@[a-z0-9~-][a-z0-9._~-]{0,213}/)?[a-z0-9~-][a-z0-9._~-]{0,213}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+!_-]{0,63}$")
REGISTRY_MAX_BYTES = 2 * 1024 * 1024


class InvalidPackageName(ValueError):
    pass


def validate_pypi_name(name: str) -> str:
    if not isinstance(name, str) or not _PYPI_NAME.match(name) or ".." in name:
        raise InvalidPackageName("invalid PyPI package name")
    return name


def validate_npm_name(name: str) -> str:
    if not isinstance(name, str) or len(name) > 214 or not _NPM_NAME.match(name) or ".." in name:
        raise InvalidPackageName("invalid npm package name")
    return name


@dataclass(frozen=True)
class PackageMetadata:
    ecosystem: str
    name: str
    version: str
    license: LicenseEvaluation
    license_raw: str
    homepage: str | None           # untrusted string, never fetched here
    repository: str | None         # untrusted string, never fetched here
    source_url: str
    sha256: str
    executable: bool = False


def _str(v: object, limit: int = 500) -> str | None:
    return v[:limit] if isinstance(v, str) and v.strip() else None


def _load(doc_text_bytes: bytes) -> dict:
    try:
        data = json.loads(doc_text_bytes.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RetrievalDenied("fetch_failed", "registry returned invalid json") from exc
    if not isinstance(data, dict):
        raise RetrievalDenied("fetch_failed", "unexpected registry payload")
    return data


class RegistryClient:
    def __init__(self, retriever: PublicKnowledgeRetriever, *, license_policy: LicensePolicy = DEFAULT_LICENSE_POLICY,
                 pypi_host: str = "pypi.org", npm_host: str = "registry.npmjs.org") -> None:
        self._r, self._lp = retriever, license_policy
        self._pypi, self._npm = pypi_host, npm_host

    def _get(self, url: str) -> tuple[dict, str, str]:
        if self._r.policy.enabled and validate_url(url, self._r.policy).entry.kind != "registry":
            raise RetrievalDenied("host_not_allowed", "source is not a registry entry")     # checked before any DNS
        res = self._r._fetcher.fetch(url, max_bytes=REGISTRY_MAX_BYTES)
        return _load(res.body), res.final_url, res.raw_sha256

    def pypi(self, name: str) -> PackageMetadata:
        name = validate_pypi_name(name)
        data, url, digest = self._get(f"https://{self._pypi}/pypi/{quote(name, safe='')}/json")
        info = data.get("info") if isinstance(data.get("info"), dict) else {}
        raw = _str(info.get("license_expression")) or _str(info.get("license"))
        if not raw or len(raw) > 100:                       # a long "license" field is the license TEXT, not an id
            classifiers = [c for c in info.get("classifiers", []) if isinstance(c, str) and c.startswith("License ::")]
            raw = classifiers[0] if classifiers else None
        urls = info.get("project_urls") if isinstance(info.get("project_urls"), dict) else {}
        repo = next((_str(v) for k, v in urls.items() if str(k).lower() in ("source", "repository", "source code", "github")), None)
        return self._build("pypi", name, _str(info.get("version"), 64) or "", raw, _str(info.get("home_page")) or
                           _str(urls.get("Homepage")), repo, url, digest)

    def npm(self, name: str) -> PackageMetadata:
        name = validate_npm_name(name)
        # "/latest" returns only the latest version document (small); the full packument can be many MiB
        data, url, digest = self._get(f"https://{self._npm}/{name.replace('/', '%2F')}/latest")
        lic = data.get("license")
        raw = lic if isinstance(lic, str) else (lic.get("type") if isinstance(lic, dict) else None)
        repo = data.get("repository")
        repo_url = repo if isinstance(repo, str) else (repo.get("url") if isinstance(repo, dict) else None)
        return self._build("npm", name, _str(data.get("version"), 64) or "", _str(raw), _str(data.get("homepage")),
                           _str(repo_url), url, digest)

    def _build(self, eco: str, name: str, version: str, raw: str | None, homepage: str | None, repo: str | None,
               url: str, digest: str) -> PackageMetadata:
        if version and not _VERSION.match(version):
            version = ""
        ids = [raw] if raw else []
        return PackageMetadata(ecosystem=eco, name=name, version=version,
                               license=self._lp.evaluate(ids, source="registry_metadata"), license_raw=raw or "",
                               homepage=homepage, repository=repo, source_url=url, sha256=digest)

