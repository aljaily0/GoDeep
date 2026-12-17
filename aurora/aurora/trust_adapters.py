"""Cosign / Vault / real deploy adapters - UNTESTED, NOT WIRED, NOT WORKING INTEGRATIONS.

No cosign binary, Vault server or deploy target has been used to exercise these. They exist only
to document the intended mapping onto the ports in ``trust_deploy`` (see
docs/TRUST_DEPLOY_PHASE7.md) and they refuse to run. Nothing imports this module. Do not claim
Cosign/Vault/deploy support until integration tests run against real instances.

  CosignCliVerifier  -> SignatureVerifier : ``cosign verify-blob --key <pub> --signature <sig>``
                        (public-key verification replaces the symmetric HmacTestSigner).
  VaultSecretStore   -> SecretStore       : Vault KV v2 read with a per-service token/identity.
  KubernetesDeployTarget -> DeployTarget  : staging/canary/prod rollout + rollback.
"""
from __future__ import annotations


class AdapterNotWiredError(RuntimeError):
    pass


class CosignCliVerifier:
    def __init__(self, *args, **kwargs) -> None:
        raise AdapterNotWiredError("CosignCliVerifier is an untested, unwired stub")

    def verify(self, key_id: str, payload: bytes, signature: str) -> bool:
        raise AdapterNotWiredError("untested stub")


class VaultSecretStore:
    def __init__(self, *args, **kwargs) -> None:
        raise AdapterNotWiredError("VaultSecretStore is an untested, unwired stub")


class KubernetesDeployTarget:
    def __init__(self, *args, **kwargs) -> None:
        raise AdapterNotWiredError("KubernetesDeployTarget is an untested, unwired stub")
