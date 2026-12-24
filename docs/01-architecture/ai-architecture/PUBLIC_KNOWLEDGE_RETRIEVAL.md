# Public Knowledge Retrieval (`aurora/aurora/public_retrieval/`)

Retrieves real public documents and registry metadata from ADMIN-ALLOWLISTED public sources instead of asking a model.
Retrieved content is UNTRUSTED data: processed locally, sanitized, never executed, never written to disk by this
package, and always returned with provenance and a license evaluation. There is no unrestricted URL fetching.
The package does not import `backend/` (ADR-0008); the backend supplies the policy and owns the audit/egress wiring.

## Modules

| Module | Role |
|---|---|
| `policy.py` | `RetrievalPolicy` (frozen, `enabled=False` by default), `SourceEntry`, `RetrievalDenied(code)` |
| `net.py` | URL validation, public-address check, DNS pinning, redirect handling, streaming caps (`SafeFetcher`) |
| `content.py` | charset/binary checks, HTML to text, code-block extraction, sanitization, injection and secret findings |
| `license.py` | SPDX/fingerprint detection, `LicensePolicy`, `LicenseEvaluation` |
| `registries.py` | `RegistryClient.pypi(name)` / `.npm(name)` metadata lookups |
| `fetcher.py` | `PublicKnowledgeRetriever.fetch(url, purpose=...)` facade, `RetrievedDocument` |

## Policy

`SourceEntry(kind, host, path_prefixes=(), ports=(), license_hint=None)`; `kind` is `docs|registry|repository|standard`.
`host` is an exact lowercase ASCII host or an explicit `*.example.org` wildcard (subdomains only, never the apex).
Path prefixes match whole segments (`/docs` matches `/docs` and `/docs/x`, not `/docsx`; dot segments and encoded
dot segments are refused). Port 443 is implied; other ports only if listed. `license_hint` is an admin-asserted SPDX id
used only when nothing is detected in the content.

`RetrievalPolicy(enabled=False, sources=(), allowed_content_types=(text/html, text/plain, text/markdown,
application/json), max_bytes=2 MiB, connect_timeout=5, read_timeout=10, total_timeout=20, max_redirects=3,
user_agent=<generic>)`. Tenant restrictions = the host passes a narrower policy.

## Network safety

1. The URL is validated first, purely: https only, no userinfo, no whitespace/control/backslash characters, no IP
   literal in any notation (dotted, decimal, octal, hex, IPv6), IDNA-normalised (homographs become `xn--` hosts that are
   not on the list), port rule, allowlist match. **No DNS lookup happens before the allowlist matched.**
2. The host is resolved once per hop through an injectable resolver. EVERY returned address must be globally routable:
   loopback, RFC1918, link-local (incl. 169.254.169.254), CGNAT 100.64/10, multicast, reserved, unspecified, ULA fc00::/7
   (incl. fd00:ec2::254), site-local, and everything inside `::/8` (IPv4-compatible, IPv4-mapped, NAT64) are refused;
   6to4 (2002::/16) and Teredo are refused unless every embedded IPv4 is global.
3. **DNS pinning.** `PinnedHTTPSConnection.connect()` calls `socket.create_connection((validated_ip, port))`, then
   `ssl.create_default_context().wrap_socket(sock, server_hostname=host)`. The TCP target is the validated IP literal; SNI,
   certificate verification and hostname checking use the original hostname (`CERT_REQUIRED`, `check_hostname=True`,
   always on). The system resolver is not consulted again, so a rebinding between check and connect cannot change the
   destination. The `Host` header carries the hostname. Implemented with the stdlib (`http.client`), not httpx, because
   httpx has no supported per-request connect-target override; environment proxy variables are therefore never used.
4. Redirects are never auto-followed. Each `Location` is resolved against the current URL and goes through steps 1-3
   again (refusals reported as `redirect_not_allowed`, or `address_not_public` for a private resolution); the chain is
   limited to `max_redirects` (`too_many_redirects`, which also catches loops).
5. Only `GET`. Streaming read with a hard wire-byte cap (the stream is aborted at the chunk that crosses the cap) and a
   cap on DECODED bytes (`gzip`/`deflate` inflated with a `max_length`; other encodings are refused). `Content-Length`
   above the cap is refused early. Content-type must be allowlisted; binary magic numbers (zip, gzip, ELF, PE, PDF,
   images) behind a text type, unknown charsets, UTF-7 and similar are refused. Total deadline plus socket timeouts.

## RetrievedDocument

`requested_url, final_url, redirects, resolved_ip, tls_verified, retrieved_at (UTC), content_type, size (decoded bytes),
sha256 (digest of the raw wire bytes), source_kind, purpose, license (LicenseEvaluation), injection_findings,
injection_flagged, secret_findings (rule + line only, never values), text (sanitized, untrusted), code_blocks
(CodeBlock: language, sanitized text, sha256, untrusted=True, executable=False), trust="untrusted", executable=False`.
`provenance()` returns a JSON-safe record without the body for audit storage.

Sanitization reuses `engineering.inspection.sanitize_text` (PEM blocks, secret-like lines, PII, English and Arabic
prompt-injection withholding) per paragraph, so one injected paragraph is replaced by `[withheld: possible prompt
injection]` without discarding the page. Findings use `retrieval.injection_findings` and `swe_scan.scan_line`.

## License governance

Detection: `SPDX-License-Identifier` headers (expressions: `OR` = licensee's best, `AND` = worst, `WITH` exceptions
dropped) and text fingerprints (MIT, BSD-2/3, Apache-2.0, ISC, MPL-2.0, LGPL, GPL-2/3, AGPL-3, SSPL, Unlicense, CC0,
PSF); registry metadata fields and classifiers are normalised. Every evaluation carries two explicit decisions:
`reference` (documentation reference) and `incorporation` (code incorporation).

`LicensePolicy` defaults: allow = MIT, BSD-2-Clause, BSD-3-Clause, Apache-2.0, ISC, PSF-2.0, CC0-1.0, Unlicense, 0BSD;
review = MPL-2.0, `LGPL-*`, and any id not listed; reject = `GPL-*`, `AGPL-*`, `SSPL-*`, unknown/missing. Multiple
detected licenses combine to the worst decision. Unknown license: `reference=allow`, `incorporation=reject`.
`fetch(..., purpose="code_reference")` raises `license_rejected` when incorporation is `reject`;
`purpose="documentation"` never raises on license but still reports the incorporation decision.

## Registry helpers

`RegistryClient(retriever).pypi(name)` -> `https://pypi.org/pypi/<name>/json`; `.npm(name)` ->
`https://registry.npmjs.org/<name>/latest` (the small latest-version document rather than the full packument).
Strict name validation (PyPI and npm grammars, no `/`, `..`, `%`, whitespace) before any URL is built; the matched
source entry must have `kind="registry"`. Returns `PackageMetadata(name, version, license, license_raw, homepage,
repository, ...)`; the URLs are untrusted strings and are never fetched; no wheel/tarball is ever downloaded.

## Error codes

`retrieval_disabled, scheme_not_allowed, host_not_allowed, address_not_public, redirect_not_allowed,
too_many_redirects, content_type_not_allowed, too_large, tls_error, timeout, fetch_failed, license_rejected`.

## Backend wiring (to be done by the host)

Build `RetrievalPolicy` from the admin-managed allowlist (per tenant), construct one `PublicKnowledgeRetriever`, route
every call through the External Data Egress Firewall and audit `provenance()` plus the denial code. Never pass private
repository content, tenant or user identifiers into `url` (query strings leave the platform): only generic public queries.

## Limitations

* No malware/antivirus scanning is available locally. Mitigations: archives and binaries are disallowed by default,
  magic-number checks, text-only content types, sanitization, code is flagged untrusted and `executable=False`, and
  nothing is ever written to disk or executed by this package. Downstream consumers must not execute retrieved code.
* License detection is heuristic (fingerprints/metadata); `review` and `reject` decisions need human or legal sign-off
  for anything beyond reference. A `license_hint` is trusted as admin-asserted.
* Default resolver is the system resolver; DNS-level filtering of hostile resolvers beyond the public-address check is
  out of scope. Certificate trust is the platform CA store.
* HTTP/1.1 only; no cookies, no authentication, no HEAD/POST.
* Real-network behaviour (TLS handshake, SNI) is verified in tests by asserting the pinned connect target and the
  `server_hostname` passed to the TLS context, not by a live connection.
