"""Server-managed repository registry for Engineering Intelligence (AURORA Phase 3).

Trust model: the operator registers repository ROOTS in server configuration (AURORA_REPO_ROOTS); each root carries an
explicit allow-list of organization ids. An administrator of an organization registers a repository as
(root_key, path RELATIVE to that root). Nothing a user supplies is ever treated as a filesystem location by itself, and
EVERY use re-runs the whole authorization chain (`provider_for`):

    row active -> row belongs to the caller's organization -> root key configured -> organization allow-listed on that
    root -> the provider re-validates the path (lexical rules, no symlink/junction on any component, inside the root).

Absolute host paths exist only inside this process: they are never returned by an API, audited, stored, logged or put into
model input (the provider's `describe()` returns a name only; errors carry stable codes, not paths). Read-only: the
provider opens files with "rb" and the package has no write, subprocess, git or network code path.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from aurora.engineering.repository import LocalDirectoryProvider, RepositoryError, RepositoryProvider

log = logging.getLogger("ai_business_os.engineering_repos")

CLASSIFICATIONS = ("public", "internal", "confidential", "restricted")
_ROOT_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class RepoAuthError(Exception):
    """The repository cannot be used by this organization right now. `code` is stable and carries no host path."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code)
        self.code, self.message = code, message or code


@dataclass(frozen=True)
class RootSpec:
    path: str                      # absolute directory; server-side only
    organizations: frozenset[int]

    def __repr__(self) -> str:    # never print the host path
        return f"RootSpec(organizations={sorted(self.organizations)})"


def parse_roots(raw: str | None) -> tuple[dict[str, RootSpec], list[str]]:
    """Parse AURORA_REPO_ROOTS. Returns (valid roots, problems). Invalid roots are dropped (fail closed); problem texts
    never contain absolute paths."""
    problems: list[str] = []
    text = (raw or "").strip() or "{}"
    try:
        data = json.loads(text)
    except ValueError:
        return {}, ["AURORA_REPO_ROOTS is not valid JSON"]
    if not isinstance(data, dict):
        return {}, ["AURORA_REPO_ROOTS must be a JSON object"]
    roots: dict[str, RootSpec] = {}
    for key, spec in data.items():
        if not isinstance(key, str) or not _ROOT_KEY.match(key):
            problems.append("AURORA_REPO_ROOTS: invalid root key")
            continue
        if not isinstance(spec, dict) or set(spec) - {"path", "organizations"}:
            problems.append(f"AURORA_REPO_ROOTS[{key}]: must be an object with path and organizations")
            continue
        path, orgs = spec.get("path"), spec.get("organizations")
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            problems.append(f"AURORA_REPO_ROOTS[{key}]: path is required")
            continue
        if not Path(path).is_absolute():
            problems.append(f"AURORA_REPO_ROOTS[{key}]: path must be absolute")
            continue
        if not Path(path).is_dir():
            problems.append(f"AURORA_REPO_ROOTS[{key}]: path is not an existing directory")
            continue
        if not isinstance(orgs, list) or not orgs or any(isinstance(o, bool) or not isinstance(o, int) for o in orgs):
            problems.append(f"AURORA_REPO_ROOTS[{key}]: organizations must be a non-empty list of organization ids")
            continue
        roots[key] = RootSpec(path, frozenset(orgs))
    return roots, problems


def configured_roots(config: Any = None) -> dict[str, RootSpec]:
    """The valid, administratively registered roots (invalid entries are ignored and logged without paths)."""
    if config is None:
        from app.config import settings as config
    roots, problems = parse_roots(config.aurora_repo_roots)
    for p in problems:
        log.warning("repository root configuration problem: %s", p)
    return roots


def provider_for(repo_row: Any, config: Any = None, *, organization_id: int | None = None) -> RepositoryProvider:
    """The read-only provider of a registered repository, after the full authorization chain (re-run at EVERY use)."""
    if repo_row is None:
        raise RepoAuthError("repository_not_found", "Repository not found")
    if organization_id is not None and repo_row.organization_id != organization_id:
        raise RepoAuthError("repository_not_found", "Repository not found")      # never reveal another tenant's row
    if repo_row.status != "active":
        raise RepoAuthError("repository_disabled", "The repository is disabled")
    if repo_row.provider != "local":
        raise RepoAuthError("repository_provider_unsupported", "Repository provider is not supported")
    roots = configured_roots(config)
    root = roots.get(repo_row.root_key)
    if root is None:
        raise RepoAuthError("repository_root_not_configured", "The repository root is not registered on the server")
    if repo_row.organization_id not in root.organizations:
        raise RepoAuthError("repository_not_allowlisted", "The organization is not allowed to use this repository root")
    try:
        return LocalDirectoryProvider(root.path, repo_row.relative_path, name=repo_row.name)
    except RepositoryError as exc:
        raise RepoAuthError("repository_unavailable", f"Repository path was refused ({exc.code})") from None


def source_dir(provider: RepositoryProvider) -> str:
    """The server-side directory of an AUTHORIZED provider (Phase 4+5: the only input of the isolated git clone). It must
    only ever be obtained from `provider_for`, which re-ran the whole authorization chain; it is never stored, logged,
    audited or returned by an API."""
    path = getattr(provider, "_dir", None)
    if path is None:
        raise RepoAuthError("repository_provider_unsupported", "Repository provider has no local directory")
    return str(path)


def validate_registration(organization_id: int, root_key: str, relative_path: str, name: str,
                          config: Any = None) -> RepositoryProvider:
    """Authorization + path validation for a NEW registration (same chain as provider_for, without a row)."""
    roots = configured_roots(config)
    root = roots.get(root_key)
    if root is None:
        raise RepoAuthError("repository_root_not_configured", "The repository root is not registered on the server")
    if organization_id not in root.organizations:
        raise RepoAuthError("repository_not_allowlisted", "The organization is not allowed to use this repository root")
    try:
        return LocalDirectoryProvider(root.path, relative_path, name=name)
    except RepositoryError as exc:
        raise RepoAuthError("repository_unavailable", f"Repository path was refused ({exc.code})") from None


def repository_json(row: Any) -> dict[str, Any]:
    """API shape of a registered repository: root KEY and relative path only (no absolute path)."""
    return {"id": row.id, "organization_id": row.organization_id, "name": row.name, "provider": row.provider,
            "root_key": row.root_key, "relative_path": row.relative_path, "classification": row.classification,
            "status": row.status, "execution_profile": getattr(row, "execution_profile", None),
            "created_by": row.created_by,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None}


def revision_dict(provider: RepositoryProvider) -> Mapping[str, Any]:
    return provider.revision().to_dict()
