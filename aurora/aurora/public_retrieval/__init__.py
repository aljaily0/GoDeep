"""Public Knowledge Retrieval: allowlisted, SSRF-safe, DNS-pinned retrieval of public documentation/metadata with
provenance and license evaluation. Retrieved content is UNTRUSTED, processed locally and never executed.
Does not import ``backend`` (ADR-0008)."""
from .content import CodeBlock
from .fetcher import PublicKnowledgeRetriever, RetrievedDocument
from .license import (DEFAULT_LICENSE_POLICY, LicenseEvaluation, LicensePolicy, detect_licenses, normalize_license)
from .net import SafeFetcher, is_public_address
from .policy import CODES, RetrievalDenied, RetrievalPolicy, SourceEntry
from .registries import InvalidPackageName, PackageMetadata, RegistryClient

__all__ = ["CODES", "CodeBlock", "DEFAULT_LICENSE_POLICY", "InvalidPackageName", "LicenseEvaluation", "LicensePolicy",
           "PackageMetadata", "PublicKnowledgeRetriever", "RegistryClient", "RetrievalDenied", "RetrievalPolicy",
           "RetrievedDocument", "SafeFetcher", "SourceEntry", "detect_licenses", "is_public_address",
           "normalize_license"]
