"""License governance, registry helpers and the facade's license gate. No network."""
from __future__ import annotations

import json

import pytest

from aurora.public_retrieval import (InvalidPackageName, LicensePolicy, PublicKnowledgeRetriever, RegistryClient,
                                     RetrievalDenied, RetrievalPolicy, SourceEntry, detect_licenses, normalize_license)
from aurora.public_retrieval.registries import validate_npm_name, validate_pypi_name

PUBLIC = "93.184.216.34"
LP = LicensePolicy()

MIT_TEXT = "MIT License\n\nPermission is hereby granted, free of charge, to any person obtaining a copy of this software"
APACHE_TEXT = "Apache License\nVersion 2.0, January 2004"
GPL3_TEXT = "GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007"
LGPL_TEXT = "GNU LESSER GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007"
AGPL_TEXT = "GNU AFFERO GENERAL PUBLIC LICENSE\nVersion 3"
BSD3 = "Redistribution and use in source and binary forms, with or without modification ... Neither the name of X"
BSD2 = "Redistribution and use in source and binary forms, with or without modification, are permitted"
ISC = "Permission to use, copy, modify, and/or distribute this software for any purpose with or without fee is hereby"


@pytest.mark.parametrize("text,spdx", [
    (MIT_TEXT, "MIT"), (APACHE_TEXT, "Apache-2.0"), (GPL3_TEXT, "GPL-3.0-only"), (LGPL_TEXT, "LGPL-3.0-only"),
    (AGPL_TEXT, "AGPL-3.0-only"), (BSD3, "BSD-3-Clause"), (BSD2, "BSD-2-Clause"), (ISC, "ISC"),
    ("Mozilla Public License Version 2.0", "MPL-2.0"), ("Server Side Public License VERSION 1", "SSPL-1.0"),
    ("This is free and unencumbered software released into the public domain.", "Unlicense"),
    ("CC0 1.0 Universal", "CC0-1.0"), ("PYTHON SOFTWARE FOUNDATION LICENSE VERSION 2", "PSF-2.0"),
    ("GNU GENERAL PUBLIC LICENSE Version 2, June 1991", "GPL-2.0-only"),
    ("# SPDX-License-Identifier: Apache-2.0\nimport x", "Apache-2.0"),
])
def test_detection(text, spdx):
    assert detect_licenses(text) == [spdx]


def test_detect_none():
    assert detect_licenses("just some text about licensing") == []


@pytest.mark.parametrize("ids,incorp", [
    (["MIT"], "allow"), (["BSD-2-Clause"], "allow"), (["BSD-3-Clause"], "allow"), (["Apache-2.0"], "allow"),
    (["ISC"], "allow"), (["PSF-2.0"], "allow"), (["CC0-1.0"], "allow"), (["Unlicense"], "allow"), (["0BSD"], "allow"),
    (["MPL-2.0"], "review"), (["LGPL-2.1-only"], "review"), (["LGPL-3.0-or-later"], "review"),
    (["GPL-2.0-only"], "reject"), (["GPL-3.0-or-later"], "reject"), (["AGPL-3.0-only"], "reject"),
    (["SSPL-1.0"], "reject"), (["GPL-2.0+"], "reject"), ([], "reject"), (["UNKNOWN"], "reject"),
    (["Zlib"], "reject"), (["Some-Weird-1.0"], "review"),
    (["MIT OR GPL-3.0-only"], "allow"), (["MIT AND GPL-3.0-only"], "reject"), (["GPL-2.0-only WITH Classpath-exception-2.0"], "reject"),
    (["Apache-2.0", "GPL-3.0-only"], "reject"), (["MIT", "MPL-2.0"], "review"),
    (["MIT License"], "allow"), (["Apache Software License"], "allow"),
])
def test_incorporation_decisions(ids, incorp):
    ev = LP.evaluate(ids)
    assert ev.incorporation == incorp and ev.reasons
    assert ev.to_dict()["usage"]["code_incorporation"] == incorp


def test_unknown_license_documentation_reference_only():
    ev = LP.evaluate([])
    assert ev.incorporation == "reject" and ev.reference == "allow" and ev.source == "none"
    assert LP.evaluate(["GPL-3.0-only"]).reference == "review"
    assert LP.evaluate(["MIT"]).reference == "allow"


def test_normalize():
    assert normalize_license("MIT License") == "MIT"
    assert normalize_license("License :: OSI Approved :: Apache Software License") == "Apache-2.0"
    assert normalize_license("") == "UNKNOWN" and normalize_license(None) == "UNKNOWN"
    assert normalize_license("Other/Proprietary") == "UNKNOWN"


# ------------------------------------------------------------------------------------------ facade gate
class Resp:
    def __init__(self, ctype, body):
        self.status, self.tls_verified = 200, True
        self.headers, self._b = [("content-type", ctype)], body

    def iter_raw(self, chunk=16384):
        yield self._b

    def close(self):
        pass


def make(routes, entries=None):
    pol = RetrievalPolicy(enabled=True, sources=tuple(entries or (
        SourceEntry("repository", "raw.example.org"), SourceEntry("registry", "pypi.org"),
        SourceEntry("registry", "registry.npmjs.org"), SourceEntry("docs", "docs.example.org"))))
    seen = []

    def transport(req):
        seen.append(req)
        return routes[(req.host, req.path_query)]
    return PublicKnowledgeRetriever(pol, resolver=lambda h, p: [PUBLIC], transport=transport), seen


def test_code_reference_with_prohibited_or_unknown_license_rejected():
    r, _ = make({("raw.example.org", "/gpl"): Resp("text/plain", (GPL3_TEXT + "\ndef f(): pass").encode()),
                 ("raw.example.org", "/none"): Resp("text/plain", b"def f(): pass"),
                 ("raw.example.org", "/mit"): Resp("text/plain", (MIT_TEXT + "\ndef f(): pass").encode()),
                 ("raw.example.org", "/mpl"): Resp("text/plain", b"# SPDX-License-Identifier: MPL-2.0\nx=1")})
    for path in ("/gpl", "/none"):
        with pytest.raises(RetrievalDenied) as e:
            r.fetch("https://raw.example.org" + path, purpose="code_reference")
        assert e.value.code == "license_rejected"
    assert r.fetch("https://raw.example.org/mit", purpose="code_reference").license.incorporation == "allow"
    assert r.fetch("https://raw.example.org/mpl", purpose="code_reference").license.incorporation == "review"


def test_documentation_purpose_allows_reference_but_marks_incorporation_reject():
    r, _ = make({("raw.example.org", "/none"): Resp("text/plain", b"def f(): pass")})
    d = r.fetch("https://raw.example.org/none", purpose="documentation")
    assert d.license.reference == "allow" and d.license.incorporation == "reject" and d.executable is False
    with pytest.raises(ValueError):
        r.fetch("https://raw.example.org/none", purpose="execute")        # type: ignore[arg-type]


def test_admin_hint_used_only_when_nothing_detected():
    ents = (SourceEntry("docs", "docs.example.org", license_hint="CC0-1.0"),)
    r, _ = make({("docs.example.org", "/a"): Resp("text/plain", b"plain"),
                 ("docs.example.org", "/b"): Resp("text/plain", GPL3_TEXT.encode())}, ents)
    a = r.fetch("https://docs.example.org/a", purpose="code_reference")
    assert a.license.source == "admin_asserted" and a.license.incorporation == "allow"
    with pytest.raises(RetrievalDenied):
        r.fetch("https://docs.example.org/b", purpose="code_reference")     # detected text wins over the hint


# ------------------------------------------------------------------------------------------ registries
def test_package_name_validation():
    for ok in ("requests", "Django", "a", "zope.interface", "my-pkg_1"):
        assert validate_pypi_name(ok) == ok
    for bad in ("", "-x", "x-", "../etc", "a/b", "a b", "x" * 300, "a..b", "http://evil", "a%2fb", "é", "a;b"):
        with pytest.raises(InvalidPackageName):
            validate_pypi_name(bad)
    for ok in ("express", "@types/node", "left-pad", "a.b"):
        assert validate_npm_name(ok) == ok
    for bad in ("", "Express", "@/x", "@a/b/c", "../x", "a b", "_x", ".x", "x" * 215, "@types", "a//b", "a..b"):
        with pytest.raises(InvalidPackageName):
            validate_npm_name(bad)


def test_pypi_lookup_metadata_only():
    body = json.dumps({"info": {"name": "requests", "version": "2.32.3", "license": "Apache-2.0",
                                "home_page": "https://requests.readthedocs.io",
                                "project_urls": {"Source": "https://github.com/psf/requests"}},
                       "urls": [{"url": "https://files.example/x.whl"}]}).encode()
    r, seen = make({("pypi.org", "/pypi/requests/json"): Resp("application/json", body)})
    m = RegistryClient(r).pypi("requests")
    assert (m.name, m.version, m.license.incorporation, m.repository) == (
        "requests", "2.32.3", "allow", "https://github.com/psf/requests")
    assert m.executable is False and [q.host for q in seen] == ["pypi.org"]      # nothing else was contacted


def test_pypi_classifier_fallback_and_long_license_text():
    body = json.dumps({"info": {"name": "x", "version": "1.0", "license": "L" * 500,
                                "classifiers": ["License :: OSI Approved :: MIT License"]}}).encode()
    r, _ = make({("pypi.org", "/pypi/x/json"): Resp("application/json", body)})
    assert RegistryClient(r).pypi("x").license.spdx_ids == ("License :: OSI Approved :: MIT License",)
    assert RegistryClient(r).pypi("x").license.incorporation == "allow"


def test_npm_lookup_scoped_and_gpl_and_missing():
    gpl = json.dumps({"name": "@s/p", "version": "1.0.0", "license": "GPL-3.0",
                      "repository": {"url": "git+https://github.com/s/p.git"}}).encode()
    none = json.dumps({"name": "q", "version": "1.0.0"}).encode()
    r, seen = make({("registry.npmjs.org", "/@s%2Fp/latest"): Resp("application/json", gpl),
                    ("registry.npmjs.org", "/q/latest"): Resp("application/json", none)})
    c = RegistryClient(r)
    m = c.npm("@s/p")
    assert m.license.incorporation == "reject" and m.repository.startswith("git+https://github.com/")
    assert c.npm("q").license.incorporation == "reject" and c.npm("q").license.source == "none"


def test_registry_requires_registry_entry_and_no_ssrf_via_name():
    r, seen = make({}, entries=(SourceEntry("docs", "pypi.org"),))
    with pytest.raises(RetrievalDenied) as e:
        RegistryClient(r).pypi("requests")
    assert e.value.code == "host_not_allowed"
    with pytest.raises(InvalidPackageName):
        RegistryClient(r).pypi("requests/../../admin")
    with pytest.raises(InvalidPackageName):
        RegistryClient(r).npm("@evil.com/x/../y")


def test_registry_invalid_json():
    r, _ = make({("pypi.org", "/pypi/x/json"): Resp("application/json", b"[1,2]")})
    with pytest.raises(RetrievalDenied):
        RegistryClient(r).pypi("x")
