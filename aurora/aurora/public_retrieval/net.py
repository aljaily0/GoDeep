"""Network safety: URL validation, allowlist check BEFORE DNS, global-address enforcement, DNS-pinned HTTPS fetch.

DNS pinning: the hostname is resolved exactly once per hop through the injectable resolver; every returned address must
be globally routable; the TCP connection is then opened to that VALIDATED IP literal (``PinnedHTTPSConnection.connect``
calls ``socket.create_connection((ip, port))``), while TLS SNI and certificate/hostname verification are still done
against the original hostname (``ssl.create_default_context().wrap_socket(sock, server_hostname=host)``). The system
resolver is never consulted again for that hop, so a DNS rebinding between check and connect cannot redirect the
connection. Redirects are never followed automatically; every Location goes through the whole pipeline again.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Callable, Iterator, Protocol
from urllib.parse import SplitResult, quote, urljoin, urlsplit

from .policy import RetrievalDenied, RetrievalPolicy, SourceEntry, host_is_ip_like

Resolver = Callable[[str, int], list[str]]
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_ALLOWED_ENCODINGS = {"", "identity", "gzip", "x-gzip", "deflate"}


# ------------------------------------------------------------------------------------------------ addresses
def is_public_address(value: str) -> bool:
    """True only for a globally routable unicast address. IPv6 forms that embed IPv4: mapped, compatible and NAT64
    (all inside ::/8) are always refused; 6to4 / Teredo are allowed only if every embedded IPv4 is global."""
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return ip.is_global and not ip.is_multicast and not ip.is_reserved
    packed = ip.packed
    if packed[0] == 0:                       # ::/8: unspecified, loopback, IPv4-compatible, IPv4-mapped, NAT64
        return False
    if ip.is_site_local or (packed[0] & 0xFE) == 0xFC:       # fec0::/10 and fc00::/7 (ULA, incl. fd00:ec2::254)
        return False
    if ip.sixtofour is not None:
        return ip.sixtofour.is_global
    if ip.teredo is not None:
        return all(a.is_global for a in ip.teredo)
    if ip.is_multicast or ip.is_link_local or ip.is_loopback or ip.is_unspecified or ip.is_reserved:
        return False
    return ip.is_global


def default_resolver(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise RetrievalDenied("fetch_failed", "dns resolution failed") from exc
    seen: list[str] = []
    for info in infos:
        addr = info[4][0]
        if addr not in seen:
            seen.append(addr)
    return seen


# ------------------------------------------------------------------------------------------------ URL
@dataclass(frozen=True)
class Target:
    url: str
    host: str          # lowercase IDNA ASCII
    port: int
    path_query: str
    entry: SourceEntry


_BAD_URL_CHARS = set(" \t\r\n\\\x00") | {chr(c) for c in range(0x20)} | {chr(0x7F)}


def validate_url(url: str, policy: RetrievalPolicy, *, redirect: bool = False) -> Target:
    """Scheme / userinfo / port / IDNA / allowlist checks. Pure: no DNS. Raises RetrievalDenied."""
    deny_code = "redirect_not_allowed" if redirect else None

    def deny(code: str, detail: str = "") -> RetrievalDenied:
        return RetrievalDenied(deny_code or code, detail)

    if not isinstance(url, str) or not url or any(ch in _BAD_URL_CHARS for ch in url):
        raise deny("host_not_allowed", "malformed url")
    try:
        parts: SplitResult = urlsplit(url)
        port = parts.port
        raw_host = parts.hostname
    except ValueError as exc:
        raise deny("host_not_allowed", "malformed url") from exc
    if parts.scheme.lower() != "https":
        raise deny("scheme_not_allowed", "https only")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise deny("host_not_allowed", "userinfo not allowed")
    if not raw_host or host_is_ip_like(raw_host):
        raise deny("host_not_allowed", "ip literal or missing host")
    try:
        host = raw_host.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise deny("host_not_allowed", "invalid host") from exc
    if host_is_ip_like(host):
        raise deny("host_not_allowed", "ip literal")
    port = 443 if port is None else port
    path = parts.path or "/"
    entry = policy.match(host, port, path)
    if entry is None:
        raise deny("host_not_allowed", "not on the allowlist")
    path_query = quote(path, safe="/%:@!$&'()*+,;=-._~") + (f"?{parts.query}" if parts.query else "")
    return Target(url=parts._replace(fragment="").geturl(), host=host, port=port, path_query=path_query, entry=entry)


def resolve_public(host: str, port: int, resolver: Resolver) -> list[str]:
    """Resolve once; EVERY address must be public, otherwise the hop is refused."""
    addrs = list(resolver(host, port))
    if not addrs:
        raise RetrievalDenied("fetch_failed", "no address")
    for a in addrs:
        if not is_public_address(a):
            raise RetrievalDenied("address_not_public", "resolved address is not globally routable")
    return addrs


# ------------------------------------------------------------------------------------------------ transport
@dataclass(frozen=True)
class PinnedRequest:
    ip: str                       # validated address to connect to
    host: str                     # hostname for SNI, certificate check and the Host header
    port: int
    path_query: str
    headers: dict[str, str]
    connect_timeout: float
    read_timeout: float
    total_timeout: float | None = None   # hard wall-clock budget for the whole exchange (watchdog; see pinned_transport)


class RawResponse(Protocol):
    status: int
    headers: list[tuple[str, str]]          # lowercase names
    tls_verified: bool

    def iter_raw(self, chunk: int = 16384) -> Iterator[bytes]: ...
    def close(self) -> None: ...


Transport = Callable[[PinnedRequest], RawResponse]


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection whose TCP target is a pre-validated IP while SNI/verification use the hostname."""

    watched_sock: socket.socket | None = None

    def __init__(self, req: PinnedRequest, context: ssl.SSLContext | None = None) -> None:
        super().__init__(req.host, req.port, timeout=req.connect_timeout,
                         context=context or ssl.create_default_context())
        self._pinned_ip = req.ip
        self._ctx = context or ssl.create_default_context()

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._ctx.wrap_socket(sock, server_hostname=self.host)   # verify_mode=CERT_REQUIRED, hostname check
        except Exception:
            sock.close()
            raise


class _HttpResponse:
    def __init__(self, conn: http.client.HTTPSConnection, resp: http.client.HTTPResponse,
                 watchdog: threading.Timer | None = None, expired: threading.Event | None = None) -> None:
        self._conn, self._resp, self._watchdog = conn, resp, watchdog
        self._expired = expired or threading.Event()
        self.status = resp.status
        self.headers = [(k.lower(), v) for k, v in resp.getheaders()]
        self.tls_verified = True            # a completed handshake with CERT_REQUIRED + check_hostname

    def iter_raw(self, chunk: int = 16384) -> Iterator[bytes]:
        while True:
            try:
                data = self._resp.read(chunk)
            except Exception as exc:
                if self._expired.is_set():
                    raise TimeoutError("total timeout") from exc
                raise
            if self._expired.is_set():      # the cut looks like a normal end of stream: never accept a truncated body
                raise TimeoutError("total timeout")
            if not data:
                return
            yield data

    def close(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
        try:
            self._resp.close()
        finally:
            self._conn.close()


def _abort_connection(conn: http.client.HTTPSConnection, expired: threading.Event) -> None:
    """Watchdog action: unblock any pending recv by shutting the socket down. ``expired`` is set first, because on POSIX
    the reader sees a clean EOF after the shutdown and must be told to fail closed instead of accepting partial data."""
    expired.set()
    sock = conn.watched_sock or conn.sock
    try:
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        conn.close()
    except Exception:  # noqa: BLE001 - best effort; the reader already sees a dead socket
        pass


def pinned_transport(req: PinnedRequest) -> RawResponse:
    conn = PinnedHTTPSConnection(req)
    # Per-recv timeouts cannot bound a slow-trickle peer (one byte every few seconds keeps every recv alive), so a
    # wall-clock watchdog closes the socket when the total budget is spent - for headers AND body.
    watchdog = None
    expired = threading.Event()
    if req.total_timeout is not None:
        watchdog = threading.Timer(max(0.05, req.total_timeout), _abort_connection, args=(conn, expired))
        watchdog.daemon = True
        watchdog.start()
    try:
        conn.connect()
        conn.watched_sock = conn.sock       # http.client drops conn.sock for "Connection: close"; the watchdog needs it
        if expired.is_set():                # fired while connecting, when there was no socket to cut yet
            raise TimeoutError("total timeout")
        if conn.sock is not None:
            conn.sock.settimeout(req.read_timeout)
        conn.putrequest("GET", req.path_query, skip_host=True, skip_accept_encoding=True)
        host_header = req.host if req.port == 443 else f"{req.host}:{req.port}"
        conn.putheader("Host", host_header)
        for k, v in req.headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        resp = conn.getresponse()
        if expired.is_set():                # headers cut by the watchdog parse as complete headers
            raise TimeoutError("total timeout")
        return _HttpResponse(conn, resp, watchdog, expired)
    except BaseException as exc:
        if watchdog is not None:
            watchdog.cancel()
        conn.close()
        if expired.is_set() and isinstance(exc, Exception) and not isinstance(exc, TimeoutError):
            raise TimeoutError("total timeout") from exc
        raise


# ------------------------------------------------------------------------------------------------ fetch
@dataclass
class FetchResult:
    requested_url: str
    final_url: str
    redirects: list[str]
    resolved_ip: str
    tls_verified: bool
    status: int
    headers: dict[str, str]
    body: bytes                       # decoded (decompressed) bytes, <= policy.max_bytes
    entry: SourceEntry
    raw_sha256: str = ""


class _Decoder:
    """Streaming decoder with a hard cap on DECODED output (decompression-bomb guard)."""

    def __init__(self, encoding: str, cap: int) -> None:
        self.cap = cap
        self.total = 0
        enc = encoding.strip().lower()
        if enc not in _ALLOWED_ENCODINGS:
            raise RetrievalDenied("fetch_failed", "unsupported content-encoding")
        self._z = None if enc in ("", "identity") else zlib.decompressobj(16 + zlib.MAX_WBITS if "gzip" in enc else zlib.MAX_WBITS)

    def feed(self, data: bytes) -> bytes:
        if self._z is None:
            out = data
        else:
            parts: list[bytes] = []
            try:
                budget = self.cap - self.total
                chunk = self._z.decompress(data, budget + 1)
                parts.append(chunk)
                self.total += len(chunk)
                if self.total > self.cap or self._z.unconsumed_tail:
                    raise RetrievalDenied("too_large", "decoded body exceeds cap")
            except zlib.error as exc:
                raise RetrievalDenied("fetch_failed", "invalid compressed body") from exc
            return b"".join(parts)
        self.total += len(out)
        if self.total > self.cap:
            raise RetrievalDenied("too_large", "body exceeds cap")
        return out


class SafeFetcher:
    def __init__(self, policy: RetrievalPolicy, *, resolver: Resolver | None = None,
                 transport: Transport | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.policy = policy
        self._resolver = resolver or default_resolver
        self._transport = transport or pinned_transport
        self._clock = clock

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": self.policy.user_agent, "Accept": ", ".join(self.policy.allowed_content_types),
                "Accept-Encoding": "gzip, deflate", "Connection": "close"}

    def fetch(self, url: str, *, max_bytes: int | None = None) -> FetchResult:
        pol = self.policy
        if not pol.enabled:
            raise RetrievalDenied("retrieval_disabled")
        cap = min(max_bytes or pol.max_bytes, pol.max_bytes)
        deadline = self._clock() + pol.total_timeout
        redirects: list[str] = []
        current = url
        while True:
            target = validate_url(current, pol, redirect=bool(redirects))
            addrs = resolve_public(target.host, target.port, self._resolver)     # allowlist check came first
            ip = addrs[0]                                                          # pinned: validated literal
            req = PinnedRequest(ip=ip, host=target.host, port=target.port, path_query=target.path_query,
                                headers=self._headers(), connect_timeout=pol.connect_timeout,
                                read_timeout=pol.read_timeout, total_timeout=max(0.0, deadline - self._clock()))
            try:
                resp = self._transport(req)
            except RetrievalDenied:
                raise
            except ssl.SSLError as exc:
                raise RetrievalDenied("tls_error", type(exc).__name__) from exc
            except (TimeoutError, socket.timeout) as exc:
                raise RetrievalDenied("timeout") from exc
            except OSError as exc:
                raise RetrievalDenied("fetch_failed", type(exc).__name__) from exc
            try:
                headers = dict(resp.headers)
                if resp.status in REDIRECT_STATUSES:
                    loc = headers.get("location")
                    if not loc:
                        raise RetrievalDenied("fetch_failed", "redirect without location")
                    if len(redirects) >= pol.max_redirects:
                        raise RetrievalDenied("too_many_redirects")
                    redirects.append(target.url)
                    current = urljoin(target.url, loc.strip())
                    continue
                if not 200 <= resp.status < 300:
                    raise RetrievalDenied("fetch_failed", f"http status {resp.status}")
                self._check_type(headers)
                body, raw_hash = self._read(resp, headers, cap, deadline)
                return FetchResult(requested_url=url, final_url=target.url, redirects=redirects, resolved_ip=ip,
                                   tls_verified=bool(resp.tls_verified), status=resp.status, headers=headers,
                                   body=body, entry=target.entry, raw_sha256=raw_hash)
            except ssl.SSLError as exc:
                raise RetrievalDenied("tls_error", type(exc).__name__) from exc
            except (TimeoutError, socket.timeout) as exc:
                raise RetrievalDenied("timeout") from exc
            except OSError as exc:
                raise RetrievalDenied("fetch_failed", type(exc).__name__) from exc
            finally:
                resp.close()

    def _check_type(self, headers: dict[str, str]) -> None:
        media = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media not in self.policy.allowed_content_types:
            raise RetrievalDenied("content_type_not_allowed", media or "missing")

    def _read(self, resp: RawResponse, headers: dict[str, str], cap: int, deadline: float) -> tuple[bytes, str]:
        import hashlib
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > cap:
            raise RetrievalDenied("too_large", "content-length exceeds cap")
        dec = _Decoder(headers.get("content-encoding", ""), cap)
        wire = 0
        out: list[bytes] = []
        raw_hash = hashlib.sha256()
        for chunk in resp.iter_raw():
            if self._clock() > deadline:
                raise RetrievalDenied("timeout", "total timeout")
            wire += len(chunk)
            if wire > cap:                                  # abort the stream; never buffer beyond the cap
                raise RetrievalDenied("too_large", "wire bytes exceed cap")
            raw_hash.update(chunk)
            out.append(dec.feed(chunk))
        return b"".join(out), raw_hash.hexdigest()
