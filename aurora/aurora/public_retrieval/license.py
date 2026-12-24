"""License governance for retrieved public content. Deterministic, no network.

Two explicit decisions are produced for every evaluation:
* ``reference``     - may the TEXT be used as documentation reference (summarised / cited)?
* ``incorporation`` - may CODE taken from it be incorporated into a repository? Unknown / missing / copyleft = reject.
Detected licenses combine conservatively (worst decision wins); an SPDX ``A OR B`` expression is the licensee's choice
(best wins), ``A AND B`` needs both (worst wins).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Literal

Decision = Literal["allow", "review", "reject"]
_RANK = {"allow": 0, "review": 1, "reject": 2}
UNKNOWN = "UNKNOWN"

_SPDX_HEADER = re.compile(r"SPDX-License-Identifier:\s*([A-Za-z0-9.+\-() ]{1,120})")
_SPDX_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+\-]*")

# (spdx id, all regexes must match) - ordered, most specific first. Applied to LICENSE-like text.
_FINGERPRINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("AGPL-3.0-only", (r"GNU AFFERO GENERAL PUBLIC LICENSE",)),
    ("LGPL-3.0-only", (r"GNU LESSER GENERAL PUBLIC LICENSE", r"Version 3")),
    ("LGPL-2.1-only", (r"GNU (?:LESSER|LIBRARY) GENERAL PUBLIC LICENSE", r"Version 2")),
    ("GPL-3.0-only", (r"GNU GENERAL PUBLIC LICENSE", r"Version 3")),
    ("GPL-2.0-only", (r"GNU GENERAL PUBLIC LICENSE", r"Version 2")),
    ("SSPL-1.0", (r"Server Side Public License",)),
    ("MPL-2.0", (r"Mozilla Public License", r"(?:Version )?2\.0")),
    ("Apache-2.0", (r"Apache License", r"Version 2\.0")),
    ("PSF-2.0", (r"PYTHON SOFTWARE FOUNDATION LICENSE",)),
    ("CC0-1.0", (r"CC0 1\.0 Universal|Creative Commons Zero",)),
    ("Unlicense", (r"free and unencumbered software released into the public domain",)),
    ("MIT", (r"Permission is hereby granted, free of charge, to any person obtaining a copy",)),
    ("BSD-3-Clause", (r"Redistribution and use in source and binary forms", r"Neither the name of")),
    ("BSD-2-Clause", (r"Redistribution and use in source and binary forms",)),
    ("ISC", (r"Permission to use, copy, modify, and/or distribute this software for any purpose with or without fee",)),
)

# registry metadata / classifier strings -> SPDX
_ALIASES = {
    "mit": "MIT", "mit license": "MIT", "license :: osi approved :: mit license": "MIT",
    "apache 2.0": "Apache-2.0", "apache-2.0": "Apache-2.0", "apache license 2.0": "Apache-2.0",
    "apache software license": "Apache-2.0", "apache license, version 2.0": "Apache-2.0",
    "license :: osi approved :: apache software license": "Apache-2.0",
    "bsd-3-clause": "BSD-3-Clause", "bsd 3-clause": "BSD-3-Clause", "new bsd": "BSD-3-Clause",
    "license :: osi approved :: bsd license": "BSD-3-Clause",       # PyPI's generic BSD classifier is ambiguous
    "bsd-2-clause": "BSD-2-Clause", "bsd 2-clause": "BSD-2-Clause",
    "isc": "ISC", "isc license": "ISC", "license :: osi approved :: isc license (iscl)": "ISC",
    "psf": "PSF-2.0", "psf-2.0": "PSF-2.0", "python software foundation license": "PSF-2.0",
    "license :: osi approved :: python software foundation license": "PSF-2.0",
    "cc0-1.0": "CC0-1.0", "cc0": "CC0-1.0", "unlicense": "Unlicense", "the unlicense": "Unlicense", "0bsd": "0BSD",
    "mpl-2.0": "MPL-2.0", "mozilla public license 2.0": "MPL-2.0",
    "license :: osi approved :: mozilla public license 2.0 (mpl 2.0)": "MPL-2.0",
    "gpl": "GPL-3.0-only", "gplv3": "GPL-3.0-only", "gpl-3.0": "GPL-3.0-only", "gpl-2.0": "GPL-2.0-only",
    "gplv2": "GPL-2.0-only", "license :: osi approved :: gnu general public license v3 (gplv3)": "GPL-3.0-only",
    "agpl-3.0": "AGPL-3.0-only", "agplv3": "AGPL-3.0-only", "lgpl-3.0": "LGPL-3.0-only", "lgpl-2.1": "LGPL-2.1-only",
    "sspl-1.0": "SSPL-1.0",
}
_SPDX_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]*\+?$")


def normalize_license(value: str | None) -> str:
    """One free-form license string / classifier / SPDX id -> SPDX id (or UNKNOWN). Expressions are handled by
    ``parse_spdx_expression``."""
    if not value or not isinstance(value, str):
        return UNKNOWN
    v = value.strip()
    if not v or v.lower() in ("unknown", "none", "other", "proprietary", "see license"):
        return UNKNOWN
    alias = _ALIASES.get(v.lower())
    if alias:
        return alias
    if _SPDX_ID.match(v) and any(c.isdigit() or c == "-" for c in v):
        return v
    return UNKNOWN


def parse_spdx_expression(expr: str) -> list[list[str]]:
    """``A OR B`` -> alternatives; each alternative is the list of ids that must ALL hold (``AND``). WITH exceptions are
    dropped (the exception only loosens the base license, so the base id is evaluated)."""
    expr = expr.strip().strip("()")
    alts: list[list[str]] = []
    for alt in re.split(r"\s+OR\s+", expr):
        ids: list[str] = []
        for part in re.split(r"\s+AND\s+", alt):
            part = re.split(r"\s+WITH\s+", part.strip().strip("()"))[0]
            tok = _SPDX_TOKEN.match(part.strip())
            if tok:
                ids.append(tok.group(0))
        if ids:
            alts.append(ids)
    return alts


def detect_licenses(text: str) -> list[str]:
    """SPDX identifiers found in text: ``SPDX-License-Identifier`` headers (expressions flattened as ``A OR B`` strings
    kept for the evaluator) and well-known license text fingerprints."""
    found: list[str] = []
    for m in _SPDX_HEADER.finditer(text[:200_000]):
        expr = m.group(1).strip()
        if expr and expr not in found:
            found.append(expr)
    if not found:
        head = text[:200_000]
        for spdx, patterns in _FINGERPRINTS:
            if all(re.search(p, head, re.I) for p in patterns):
                found.append(spdx)
                break
    return found


@dataclass(frozen=True)
class LicensePolicy:
    allowed: frozenset[str] = frozenset({"MIT", "BSD-2-Clause", "BSD-3-Clause", "Apache-2.0", "ISC", "PSF-2.0",
                                         "CC0-1.0", "Unlicense", "0BSD"})
    review_required: frozenset[str] = frozenset({"MPL-2.0"})
    review_prefixes: tuple[str, ...] = ("LGPL-",)
    prohibited_prefixes: tuple[str, ...] = ("GPL-", "AGPL-", "SSPL-")

    def classify(self, spdx: str) -> tuple[Decision, str]:
        i = spdx.removesuffix("+")
        if i == UNKNOWN:
            return "reject", "license unknown or missing"
        if i in self.allowed:
            return "allow", f"{spdx} is permissive and allowed"
        if i in self.review_required or any(i.startswith(p) for p in self.review_prefixes):
            return "review", f"{spdx} requires legal review"
        if any(i.startswith(p) for p in self.prohibited_prefixes) or spdx.endswith("+") and i.startswith("GPL"):
            return "reject", f"{spdx} is prohibited (copyleft)"
        return "review", f"{spdx} is not listed in the license policy"

    def _expr(self, expr: str) -> tuple[Decision, list[str]]:
        if expr.strip().lower() in _ALIASES:                 # free-form registry string such as "MIT License"
            alts = [[_ALIASES[expr.strip().lower()]]]
        else:
            alts = parse_spdx_expression(expr) or [[UNKNOWN]]
        best: tuple[Decision, list[str]] | None = None
        for ids in alts:                                      # OR: licensee picks the best alternative
            worst: Decision = "allow"
            reasons: list[str] = []
            for raw in ids:                                   # AND: all apply -> worst wins
                d, why = self.classify(normalize_license(raw))
                reasons.append(why)
                if _RANK[d] > _RANK[worst]:
                    worst = d
            if best is None or _RANK[worst] < _RANK[best[0]]:
                best = (worst, reasons)
        assert best is not None
        return best

    def evaluate(self, licenses: Iterable[str], *, source: str = "detected") -> "LicenseEvaluation":
        ids = [x for x in licenses if x and x != UNKNOWN]
        if not ids:
            return LicenseEvaluation((UNKNOWN,), "none", "reject", "allow",
                                     ("no license detected: code may not be incorporated; documentation may be "
                                      "referenced only",))
        worst: Decision = "allow"
        reasons: list[str] = []
        for expr in ids:
            d, why = self._expr(expr)
            reasons.extend(why)
            if _RANK[d] > _RANK[worst]:
                worst = d
        # an unrecognised id normalises to UNKNOWN above and is rejected for incorporation
        reference: Decision = "review" if worst == "reject" and any("prohibited" in r for r in reasons) else "allow"
        return LicenseEvaluation(tuple(ids), source, worst, reference, tuple(reasons))


@dataclass(frozen=True)
class LicenseEvaluation:
    spdx_ids: tuple[str, ...]
    source: str                      # detected | registry_metadata | admin_asserted | none
    incorporation: Decision          # decision for incorporating CODE from this content
    reference: Decision              # decision for using the TEXT as documentation reference
    reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        return {"spdx_ids": list(self.spdx_ids), "source": self.source, "incorporation": self.incorporation,
                "reference": self.reference, "reasons": list(self.reasons),
                "usage": {"documentation_reference": self.reference, "code_incorporation": self.incorporation}}


DEFAULT_LICENSE_POLICY = LicensePolicy()
