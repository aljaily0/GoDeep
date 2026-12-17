"""Authorized-asset registry + signed authorizations (Phase 6, defensive SOC/NOC only).

No action may be taken on an asset unless (a) it is registered for the tenant and (b) a valid,
signed, unexpired, unrevoked ``AssetAuthorization`` for that tenant covers the asset AND the
action class. ``AssetAuthority.verify`` fails closed on every other case. The HMAC key is
injected (never hard-coded); the store is a port (in-memory adapter here, PostgreSQL later).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable, Protocol, runtime_checkable
from uuid import uuid4

from .contracts import utc_now
from .principals import is_agent_principal

OBSERVE, TRIAGE, CONTAIN = "observe", "triage", "contain"
ACTION_CLASSES = frozenset({OBSERVE, TRIAGE, CONTAIN})


class AuthorizationDenied(Exception):
    """``reason`` is a stable machine code (asset_unknown, authorization_expired, ...)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Asset:
    asset_id: str
    tenant_id: str
    asset_type: str          # host | service | account | network | ...
    owner: str
    environment: str         # prod | staging | dev
    criticality: str = "medium"   # low | medium | high | critical


@dataclass(frozen=True)
class AssetAuthorization:
    authorization_id: str
    tenant_id: str
    asset_ids: tuple[str, ...]
    action_classes: tuple[str, ...]
    not_before: datetime
    not_after: datetime
    issuer: str
    purpose: str
    signature: str = ""

    def payload(self) -> str:
        return json.dumps(
            [self.authorization_id, self.tenant_id, sorted(self.asset_ids),
             sorted(self.action_classes), self.not_before.isoformat(),
             self.not_after.isoformat(), self.issuer, self.purpose],
            separators=(",", ":"))


@runtime_checkable
class AssetRegistryStore(Protocol):
    """State only; policy lives in ``AssetAuthority``. Reads of absent things return None/False."""
    def put_asset(self, asset: Asset) -> None: ...
    def get_asset(self, tenant_id: str, asset_id: str) -> Asset | None: ...
    def delete_asset(self, tenant_id: str, asset_id: str) -> None: ...
    def put_authorization(self, auth: AssetAuthorization) -> None: ...
    def get_authorization(self, authorization_id: str) -> AssetAuthorization | None: ...
    def revoke(self, authorization_id: str, at: datetime, by: str, reason: str) -> None: ...
    def is_revoked(self, authorization_id: str) -> bool: ...


class InMemoryAssetRegistryStore:
    def __init__(self) -> None:
        self.assets: dict[tuple[str, str], Asset] = {}
        self.auths: dict[str, AssetAuthorization] = {}
        self.revocations: dict[str, tuple[datetime, str, str]] = {}
        self._lock = threading.Lock()

    def put_asset(self, asset: Asset) -> None:
        with self._lock:
            self.assets[(asset.tenant_id, asset.asset_id)] = asset

    def get_asset(self, tenant_id: str, asset_id: str) -> Asset | None:
        return self.assets.get((tenant_id, asset_id))

    def delete_asset(self, tenant_id: str, asset_id: str) -> None:
        with self._lock:
            self.assets.pop((tenant_id, asset_id), None)

    def put_authorization(self, auth: AssetAuthorization) -> None:
        with self._lock:
            self.auths[auth.authorization_id] = auth

    def get_authorization(self, authorization_id: str) -> AssetAuthorization | None:
        return self.auths.get(authorization_id)

    def revoke(self, authorization_id: str, at: datetime, by: str, reason: str) -> None:
        with self._lock:
            self.revocations.setdefault(authorization_id, (at, by, reason))

    def is_revoked(self, authorization_id: str) -> bool:
        return authorization_id in self.revocations


def _human(actor: object, agent_ids) -> bool:
    return isinstance(actor, str) and bool(actor.strip()) and not is_agent_principal(actor, agent_ids)


class AssetAuthority:
    def __init__(self, signing_key: bytes, store: AssetRegistryStore | None = None, *,
                 clock: Callable[[], datetime] = utc_now,
                 known_agent_ids: "frozenset[str] | set[str]" = frozenset()) -> None:
        if not isinstance(signing_key, (bytes, bytearray)) or len(signing_key) < 16:
            raise ValueError("signing_key must be at least 16 bytes (inject a real secret)")
        self._key = bytes(signing_key)
        self.store: AssetRegistryStore = store if store is not None else InMemoryAssetRegistryStore()
        self._clock = clock
        self._agents = frozenset(known_agent_ids)

    def _sign(self, auth: AssetAuthorization) -> str:
        return hmac.new(self._key, auth.payload().encode(), hashlib.sha256).hexdigest()

    # --- administration (humans only; agents can never widen what they may touch) ---------
    def register_asset(self, asset: Asset, actor: str) -> None:
        if not _human(actor, self._agents):
            raise PermissionError("agents cannot register assets")
        if not (asset.asset_id and asset.tenant_id and asset.owner):
            raise ValueError("asset needs id, tenant and owner")
        self.store.put_asset(asset)

    def remove_asset(self, tenant_id: str, asset_id: str, actor: str) -> None:
        if not _human(actor, self._agents):
            raise PermissionError("agents cannot remove assets")
        self.store.delete_asset(tenant_id, asset_id)

    def issue(self, tenant_id: str, asset_ids, action_classes, not_before: datetime,
              not_after: datetime, issuer: str, purpose: str) -> AssetAuthorization:
        if not _human(issuer, self._agents):
            raise PermissionError("agents cannot issue authorizations")
        ids, acts = tuple(sorted(set(asset_ids))), tuple(sorted(set(action_classes)))
        if not ids or not acts or not purpose.strip():
            raise ValueError("authorization needs assets, action classes and a purpose")
        if not set(acts) <= ACTION_CLASSES:
            raise ValueError(f"unknown action class: {sorted(set(acts) - ACTION_CLASSES)}")
        if not_after <= not_before:
            raise ValueError("empty validity window")
        for a in ids:
            if self.store.get_asset(tenant_id, a) is None:
                raise ValueError(f"asset not registered for tenant: {a}")
        auth = AssetAuthorization(f"auth-{uuid4().hex}", tenant_id, ids, acts, not_before,
                                  not_after, issuer, purpose)
        auth = replace(auth, signature=self._sign(auth))
        self.store.put_authorization(auth)
        return auth

    def revoke(self, authorization_id: str, actor: str, reason: str) -> None:
        if not _human(actor, self._agents):
            raise PermissionError("agents cannot revoke authorizations")
        self.store.revoke(authorization_id, self._clock(), actor, reason)

    # --- verification: fail closed ---------------------------------------------------------
    def verify(self, tenant_id: str, ref: object, asset_id: object,
               action_class: str) -> AssetAuthorization:
        if not isinstance(ref, str) or not ref:
            raise AuthorizationDenied("authorization_missing")
        if not isinstance(asset_id, str) or not asset_id:
            raise AuthorizationDenied("asset_missing")
        auth = self.store.get_authorization(ref)
        if auth is None:
            raise AuthorizationDenied("authorization_unknown")
        try:
            good = hmac.compare_digest(self._sign(auth), auth.signature)
        except Exception:
            good = False
        if not good:
            raise AuthorizationDenied("signature_invalid")
        if auth.tenant_id != tenant_id:
            raise AuthorizationDenied("tenant_mismatch")
        if self.store.is_revoked(ref):
            raise AuthorizationDenied("authorization_revoked")
        try:
            now = self._clock()
            if now < auth.not_before:
                raise AuthorizationDenied("authorization_not_yet_valid")
            if now >= auth.not_after:
                raise AuthorizationDenied("authorization_expired")
        except TypeError:                      # naive vs aware: treat as expired
            raise AuthorizationDenied("authorization_expired") from None
        if asset_id not in auth.asset_ids:
            raise AuthorizationDenied("asset_not_in_scope")
        if self.store.get_asset(tenant_id, asset_id) is None:
            raise AuthorizationDenied("asset_unknown")
        if action_class not in auth.action_classes:
            raise AuthorizationDenied("action_not_in_scope")
        return auth
