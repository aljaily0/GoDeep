"""Product Capability Registry: what this installation can HONESTLY do for each product family.

Support levels per capability:
  "yes"           - implemented and executable here
  "partial"       - executable with stated limits (see `limitations`)
  "planned"       - designed, not implemented yet (never presented as available)
  "request_only"  - only an eligibility check + approval request is produced (no execution)
  "no"            - not supported here (missing toolchain or infrastructure)

`build_profiles` lists only execution profiles that EXIST today (aurora.engineering.execution.profiles); planned profiles are
named in `planned_profiles`. Changing a level to "yes" requires the implementation and its tests, never a data edit.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Mapping

Level = Literal["yes", "partial", "planned", "request_only", "no"]
CAPABILITIES: tuple[str, ...] = ("design", "prototype", "build", "test", "security", "release", "deploy")
LEVELS: tuple[str, ...] = ("yes", "partial", "planned", "request_only", "no")


@dataclass(frozen=True)
class ProductFamily:
    id: str
    title: str
    platforms: tuple[str, ...]
    languages: tuple[str, ...]
    frameworks: tuple[str, ...]
    build_tools: tuple[str, ...]
    test_tools: tuple[str, ...]
    packaging: tuple[str, ...]
    scanners: tuple[str, ...]
    infrastructure: tuple[str, ...]
    deployment_targets: tuple[str, ...]
    support: Mapping[str, Level]
    build_profiles: tuple[str, ...] = ()
    planned_profiles: tuple[str, ...] = ()
    limitations: tuple[str, ...] = field(default=())


_DESIGN_ONLY = {"design": "yes", "prototype": "yes", "build": "no", "test": "no", "security": "no", "release": "no",
                "deploy": "no"}
_SCANNERS = ("swe_scan secret scan", "sbom delta", "syft (planned)", "trivy (planned)")
_NO_TOOLCHAIN = "no pinned build/test toolchain image on this installation"

FAMILIES: tuple[ProductFamily, ...] = (
    ProductFamily(
        "backend_python", "Backend systems and APIs (Python)", ("linux container",), ("python",), ("fastapi", "stdlib"),
        ("compileall",), ("unittest",), ("source tree",), _SCANNERS, ("docker sandbox, no network",), ("request only",),
        {"design": "yes", "prototype": "yes", "build": "partial", "test": "partial", "security": "partial",
         "release": "planned", "deploy": "request_only"},
        build_profiles=("python-unittest",), planned_profiles=("python-pytest-build",),
        limitations=("build is byte-compilation only (no wheel/sdist yet)", "tests: stdlib unittest only, no network, no "
                     "dependency install", "full SBOM/vulnerability scan of artifacts planned (Increment G)")),
    ProductFamily(
        "web_application", "Web applications (static / Node)", ("browser",), ("typescript", "javascript", "html", "css"),
        ("react", "next.js"), ("node build (planned)",), ("vitest (planned)",), ("static bundle (planned)",), _SCANNERS,
        ("docker sandbox, no network",), ("request only",),
        {"design": "yes", "prototype": "yes", "build": "planned", "test": "planned", "security": "partial",
         "release": "planned", "deploy": "request_only"},
        planned_profiles=("node-build", "static-web"),
        limitations=("browser end-to-end tests are not available in the sandbox",)),
    ProductFamily(
        "enterprise_saas", "Enterprise SaaS (Python backend + web frontend)", ("linux container", "browser"),
        ("python", "typescript"), ("fastapi", "react"), ("compileall", "node build (planned)"), ("unittest",),
        ("source tree",), _SCANNERS, ("docker sandbox, no network",), ("request only",),
        {"design": "yes", "prototype": "yes", "build": "partial", "test": "partial", "security": "partial",
         "release": "planned", "deploy": "request_only"},
        build_profiles=("python-unittest",), planned_profiles=("node-build",),
        limitations=("only the Python components can be built and tested today",)),
    ProductFamily(
        "ai_application", "AI / ML applications (Python, CPU)", ("linux container",), ("python",), ("stdlib",),
        ("compileall",), ("unittest",), ("source tree",), _SCANNERS, ("docker sandbox, no network, no GPU",),
        ("request only",),
        {"design": "yes", "prototype": "yes", "build": "partial", "test": "partial", "security": "partial",
         "release": "planned", "deploy": "request_only"},
        build_profiles=("python-unittest",),
        limitations=("no GPU", "no model download in the sandbox (no network)")),
    ProductFamily(
        "microservices", "Microservices / distributed systems", ("linux container",), ("python",), ("fastapi",),
        ("compileall",), ("unittest",), ("source tree",), _SCANNERS, ("docker sandbox, no network",), ("request only",),
        {"design": "yes", "prototype": "yes", "build": "partial", "test": "partial", "security": "partial",
         "release": "planned", "deploy": "request_only"},
        build_profiles=("python-unittest",),
        limitations=("built and tested per service (Python only); no multi-service integration environment",)),
    ProductFamily(
        "mobile_application", "Mobile applications", ("android", "ios"), ("kotlin", "swift", "dart"), (), (), (), (), (),
        (), (), _DESIGN_ONLY, limitations=(_NO_TOOLCHAIN, "no mobile SDK or signing infrastructure")),
    ProductFamily(
        "desktop_application", "Desktop applications", ("windows", "macos", "linux"), (), (), (), (), (), (), (), (),
        _DESIGN_ONLY, limitations=(_NO_TOOLCHAIN, "no desktop packager")),
    ProductFamily(
        "embedded_edge", "Embedded and edge software", ("embedded",), ("c", "c++", "rust"), (), (), (), (), (), (), (),
        _DESIGN_ONLY, limitations=(_NO_TOOLCHAIN, "no cross-compilers or hardware-in-the-loop")),
    ProductFamily(
        "jvm_go_rust_dotnet", "Java / Go / Rust / .NET products", ("linux container",), ("java", "go", "rust", "c#"), (),
        (), (), (), (), (), (), _DESIGN_ONLY, limitations=(_NO_TOOLCHAIN,)),
)
FAMILIES_BY_ID: Mapping[str, ProductFamily] = {f.id: f for f in FAMILIES}
assert len(FAMILIES_BY_ID) == len(FAMILIES)
assert all(set(f.support) == set(CAPABILITIES) and set(f.support.values()) <= set(LEVELS) for f in FAMILIES)


def family(family_id: str) -> ProductFamily:
    try:
        return FAMILIES_BY_ID[family_id]
    except KeyError:
        raise KeyError(f"unknown product family {family_id!r}") from None


def family_json(f: ProductFamily) -> dict:
    return {"id": f.id, "title": f.title, "platforms": list(f.platforms), "languages": list(f.languages),
            "frameworks": list(f.frameworks), "build_tools": list(f.build_tools), "test_tools": list(f.test_tools),
            "packaging": list(f.packaging), "scanners": list(f.scanners), "infrastructure": list(f.infrastructure),
            "deployment_targets": list(f.deployment_targets), "support": dict(f.support),
            "build_profiles": list(f.build_profiles), "planned_profiles": list(f.planned_profiles),
            "limitations": list(f.limitations)}
