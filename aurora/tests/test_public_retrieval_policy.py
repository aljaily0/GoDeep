"""Allowlist matching, URL validation (SSRF tricks) and address classification. No network."""
from __future__ import annotations

import pytest

from aurora.public_retrieval import RetrievalDenied, RetrievalPolicy, SourceEntry, is_public_address
from aurora.public_retrieval.net import SafeFetcher, resolve_public, validate_url


def pol(*entries: SourceEntry, enabled: bool = True) -> RetrievalPolicy:
    return RetrievalPolicy(enabled=enabled, sources=entries)


DOCS = SourceEntry("docs", "docs.python.org")
POLICY = pol(DOCS, SourceEntry("docs", "*.example.org", path_prefixes=("/docs", "/ref/")),
             SourceEntry("registry", "pypi.org", path_prefixes=("/pypi",)))


def code(url: str, policy: RetrievalPolicy = POLICY, **kw) -> str:
    with pytest.raises(RetrievalDenied) as e:
        validate_url(url, policy, **kw)
    return e.value.code


def test_exact_host_and_default_port():
    t = validate_url("https://DOCS.python.org/3/library/os.html#x", POLICY)
    assert (t.host, t.port, t.entry.kind) == ("docs.python.org", 443, "docs")
    assert "#" not in t.url
    assert code("https://python.org/") == "host_not_allowed"
    assert code("https://evil.docs.python.org/") == "host_not_allowed"          # exact entry: no implicit subdomains
    assert code("https://docs.python.org.evil.com/") == "host_not_allowed"


def test_wildcard_is_explicit_and_excludes_apex():
    assert validate_url("https://a.example.org/docs/x", POLICY).host == "a.example.org"
    assert validate_url("https://a.b.example.org/docs", POLICY).host == "a.b.example.org"
    assert code("https://example.org/docs/x") == "host_not_allowed"
    assert code("https://badexample.org/docs/x") == "host_not_allowed"


def test_path_prefix_segment_aware():
    assert validate_url("https://a.example.org/docs", POLICY)
    assert validate_url("https://a.example.org/docs/a/b", POLICY)
    assert validate_url("https://a.example.org/ref/x", POLICY)
    assert code("https://a.example.org/docsx") == "host_not_allowed"
    assert code("https://a.example.org/docs/../secret") == "host_not_allowed"
    assert code("https://a.example.org/docs/%2e%2e/secret") == "host_not_allowed"
    assert code("https://pypi.org/simple/") == "host_not_allowed"


def test_port_rules():
    assert code("https://docs.python.org:8443/") == "host_not_allowed"
    assert validate_url("https://x.test:8443/", pol(SourceEntry("docs", "x.test", ports=(8443,)))).port == 8443
    assert code("https://docs.python.org:abc/") == "host_not_allowed"


@pytest.mark.parametrize("url,expected", [
    ("http://docs.python.org/", "scheme_not_allowed"), ("ftp://docs.python.org/", "scheme_not_allowed"),
    ("file:///etc/passwd", "scheme_not_allowed"), ("//docs.python.org/", "scheme_not_allowed"),
    ("javascript:alert(1)", "scheme_not_allowed"), ("gopher://docs.python.org/", "scheme_not_allowed"),
])
def test_scheme_not_allowed(url, expected):
    assert code(url) == expected


@pytest.mark.parametrize("url", [
    "https://localhost/", "https://127.0.0.1/", "https://[::1]/", "https://10.0.0.1/", "https://172.16.0.1/",
    "https://192.168.1.1/", "https://169.254.169.254/latest/meta-data", "https://100.64.0.1/", "https://0.0.0.0/",
    "https://[::ffff:10.0.0.1]/", "https://[2002:0a00::]/", "https://[64:ff9b::a00:1]/", "https://[fd00:ec2::254]/",
    "https://2130706433/", "https://0x7f.1/", "https://0x7f000001/", "https://017700000001/", "https://127.1/",
    "https://allowed.com@evil.com/", "https://docs.python.org@evil.com/", "https://docs.python.org:pw@evil.com/",
    "https://evil.com\\@docs.python.org/", "https://docs.python.org\\.evil.com/", "https://docs.python.org /",
    "https://docs.python.org\t/", "https://docs.python.org\n.evil.com/", "https://docs.pythön.org/",
    "https://dоcs.python.org/",                                                      # Cyrillic o homograph
    "https://xn--dcs-4cd.python.org/", "", "https:///path", "https://",
])
def test_ssrf_url_tricks_denied(url):
    assert code(url) == "host_not_allowed"


@pytest.mark.parametrize("addr", ["127.0.0.1", "10.1.2.3", "172.16.5.5", "172.31.255.255", "192.168.0.9",
                                  "169.254.169.254", "100.64.0.1", "100.127.255.255", "0.0.0.0", "224.0.0.1",
                                  "240.0.0.1", "255.255.255.255", "192.0.2.1", "198.18.0.1",
                                  "::", "::1", "::ffff:10.0.0.1", "::ffff:8.8.8.8", "::10.0.0.1", "2002:0a00::",
                                  "2002:7f00:1::1", "64:ff9b::a00:1", "64:ff9b::808:808", "64:ff9b:1::1", "fc00::1",
                                  "fd00:ec2::254", "fe80::1", "fec0::1", "ff02::1", "2001:0:0a00:1::1", "garbage", "999.1.1.1"])
def test_non_public_addresses_refused(addr):
    assert not is_public_address(addr)


@pytest.mark.parametrize("addr", ["8.8.8.8", "93.184.216.34", "2606:4700:4700::1111", "2a00:1450:4001::200e"])
def test_public_addresses_accepted(addr):
    assert is_public_address(addr)


def test_6to4_with_public_embedding_is_global():
    assert is_public_address("2002:0808:0808::1")


def test_every_resolved_address_must_be_public():
    with pytest.raises(RetrievalDenied) as e:
        resolve_public("docs.python.org", 443, lambda h, p: ["8.8.8.8", "10.0.0.5"])
    assert e.value.code == "address_not_public"
    with pytest.raises(RetrievalDenied) as e:
        resolve_public("docs.python.org", 443, lambda h, p: [])
    assert e.value.code == "fetch_failed"


def test_dns_not_consulted_before_allowlist():
    calls: list[str] = []
    f = SafeFetcher(POLICY, resolver=lambda h, p: calls.append(h) or ["8.8.8.8"],
                    transport=lambda r: (_ for _ in ()).throw(AssertionError("no connect")))
    for url in ("https://evil.com/", "http://docs.python.org/", "https://2130706433/", "https://a@docs.python.org/"):
        with pytest.raises(RetrievalDenied):
            f.fetch(url)
    assert calls == []


def test_disabled_policy_denies_everything():
    f = SafeFetcher(pol(DOCS, enabled=False), resolver=lambda h, p: pytest.fail("dns"),
                    transport=lambda r: pytest.fail("connect"))
    with pytest.raises(RetrievalDenied) as e:
        f.fetch("https://docs.python.org/")
    assert e.value.code == "retrieval_disabled"
    assert RetrievalPolicy().enabled is False


def test_policy_defaults_and_entry_validation():
    p = RetrievalPolicy()
    assert p.max_bytes == 2 * 1024 * 1024 and p.max_redirects == 3
    assert "application/zip" not in p.allowed_content_types and "text/html" in p.allowed_content_types
    assert "tenant" not in p.user_agent.lower()
    for bad in ("Docs.Python.org", "127.0.0.1", "*.", "localhost", "a b.com", "*.10.0.0.1", "0x7f.1"):
        with pytest.raises(ValueError):
            SourceEntry("docs", bad)
    with pytest.raises(ValueError):
        SourceEntry("blog", "x.example.org")
    with pytest.raises(ValueError):
        SourceEntry("docs", "x.example.org", path_prefixes=("docs",))
