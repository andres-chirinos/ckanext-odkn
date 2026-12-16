"""Dialer-level IP-pinned anti-SSRF HTTP client built on `requests` and `urllib3`."""

from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
import urllib.parse
from dataclasses import dataclass
from typing import Any

import requests
import urllib3.connection
import urllib3.connectionpool
from requests.adapters import HTTPAdapter
from urllib3.poolmanager import PoolManager

_NAT64_NETS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)
_BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".internal",
    ".localhost",
    ".lan",
    ".home",
    ".arpa",
)
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


class SSRFError(ValueError):
    """Raised when a URL, hostname, redirect, or resolved IP violates anti-SSRF policy."""


class HTTPTransportError(RuntimeError):
    """Raised on network, timeout, HTTP 5xx, or payload size/hash failures."""

    def __init__(self, message: str, *, status_code: int | None = None, is_transport: bool = True) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.is_transport = is_transport


@dataclass(frozen=True)
class FetchResult:
    """Result of a bounded, anti-SSRF HTTP GET request."""

    status_code: int
    raw_bytes: bytes
    etag: str | None
    sha256: str
    bytes_fetched: int
    final_url: str
    content_type: str = ""
    content_disposition: str = ""


def is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only if `ip_obj` (and any embedded IPv4 address) is globally routable."""
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if any(ip_obj in net for net in _NAT64_NETS):
            return False
        if ip_obj.ipv4_mapped is not None:
            candidates.append(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            candidates.append(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            candidates.extend(ip_obj.teredo)

    for cand in candidates:
        if (
            cand.is_private
            or cand.is_loopback
            or cand.is_link_local
            or cand.is_multicast
            or cand.is_reserved
            or cand.is_unspecified
            or not cand.is_global
        ):
            return False
    return True


def validate_safe_rel_path(rel_path: str) -> str:
    """Ensure a manifest-declared relative path cannot traverse directories or escape base_url."""
    if not isinstance(rel_path, str):
        raise SSRFError("Manifest relative path must be a string")
    raw = rel_path.strip()
    if not raw:
        raise SSRFError("Manifest relative path cannot be empty")
    if _CTRL_CHAR_RE.search(raw):
        raise SSRFError(f"Control characters rejected in manifest path: {rel_path!r}")
    if raw.startswith(("/", "\\")) or "\\" in raw:
        raise SSRFError(f"Absolute or backslash path rejected in manifest: {rel_path!r}")
    if _SCHEME_RE.match(raw):
        raise SSRFError(f"URI scheme rejected in manifest relative path: {rel_path!r}")
    if "?" in raw or "#" in raw:
        raise SSRFError(f"Query or fragment rejected in manifest relative path: {rel_path!r}")
    parts = raw.split("/")
    for seg in parts:
        if seg in ("", ".", ".."):
            raise SSRFError(f"Path traversal or empty segment rejected: {rel_path!r}")
    return "/".join(parts)


def validate_url_syntax(
    url: str,
    *,
    allow_insecure_http: bool = False,
    allow_loopback: bool = False,
) -> urllib.parse.ParseResult:
    """Validate URL scheme, credentials, and hostname prior to DNS resolution."""
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    scheme = parsed.scheme.lower()
    allowed_schemes = ("https", "http") if allow_insecure_http else ("https",)
    if scheme not in allowed_schemes:
        raise SSRFError(f"Disallowed URL scheme {scheme!r}; expected https://")
    if parsed.username is not None or parsed.password is not None:
        raise SSRFError("Embedded URL credentials are not permitted")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise SSRFError(f"URL is missing hostname: {url!r}")
    if not allow_loopback:
        if host in ("localhost", "localhost.localdomain") or host.endswith(_BLOCKED_HOST_SUFFIXES):
            raise SSRFError(f"Blocked internal/local hostname {host!r}")
    return parsed


def resolve_and_validate_host_ips(
    host: str,
    port: int,
    *,
    allow_loopback: bool = False,
) -> list[tuple[int, str]]:
    """Resolve `host` and assert every returned IP is globally routable (anti-DNS-rebinding)."""
    bare_host = host.strip("[]")
    try:
        direct_ip = ipaddress.ip_address(bare_host)
    except ValueError:
        direct_ip = None

    if direct_ip is not None:
        if not is_public_ip(direct_ip) and not (allow_loopback and direct_ip.is_loopback):
            raise SSRFError(f"Blocked non-public IP address {direct_ip}")
        family = socket.AF_INET6 if isinstance(direct_ip, ipaddress.IPv6Address) else socket.AF_INET
        return [(family, str(direct_ip))]

    try:
        infos = socket.getaddrinfo(bare_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise HTTPTransportError(f"DNS lookup failed for {host!r}: {exc}", is_transport=True) from exc

    if not infos:
        raise HTTPTransportError(f"DNS lookup returned no addresses for {host!r}", is_transport=True)

    validated: list[tuple[int, str]] = []
    for info in infos:
        raw_ip = str(info[4][0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise SSRFError(f"Invalid IP resolved for {host!r}: {raw_ip!r}") from exc
        if not is_public_ip(ip_obj) and not (allow_loopback and ip_obj.is_loopback):
            raise SSRFError(f"Blocked non-public resolved IP {ip_obj} for host {host!r}")
        pair = (int(info[0]), str(ip_obj))
        if pair not in validated:
            validated.append(pair)
    return validated


def _connect_pinned_socket(
    host: str,
    port: int,
    timeout: float | None,
    *,
    allow_loopback: bool = False,
    source_address: tuple[str, int] | None = None,
    socket_options: Any = None,
) -> socket.socket:
    """Open TCP socket directly to a validated IP to eliminate DNS-rebinding TOCTOU."""
    candidates = resolve_and_validate_host_ips(host, port, allow_loopback=allow_loopback)
    last_err: OSError | None = None
    for family, ip_str in candidates:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if socket_options:
                for opt in socket_options:
                    sock.setsockopt(*opt)
            if timeout is not None:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect((ip_str, port))
            return sock
        except OSError as exc:
            last_err = exc
            sock.close()
    assert last_err is not None
    raise last_err


def _build_pinned_pool_classes(allow_loopback: bool) -> tuple[type[Any], type[Any]]:
    class _PinnedHTTPConnection(urllib3.connection.HTTPConnection):
        def _new_conn(self) -> socket.socket:
            try:
                return _connect_pinned_socket(
                    self.host,
                    self.port,
                    self.timeout,
                    allow_loopback=allow_loopback,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except SSRFError:
                raise

    class _PinnedHTTPSConnection(urllib3.connection.HTTPSConnection):
        def _new_conn(self) -> socket.socket:
            # Connects to the pinned validated IP while urllib3.HTTPSConnection.connect()
            # still passes `server_hostname=self.host` for TLS SNI + cert validation.
            try:
                return _connect_pinned_socket(
                    self.host,
                    self.port,
                    self.timeout,
                    allow_loopback=allow_loopback,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except SSRFError:
                raise

    class _PinnedHTTPConnectionPool(urllib3.connectionpool.HTTPConnectionPool):
        ConnectionCls = _PinnedHTTPConnection

    class _PinnedHTTPSConnectionPool(urllib3.connectionpool.HTTPSConnectionPool):
        ConnectionCls = _PinnedHTTPSConnection

    return _PinnedHTTPConnectionPool, _PinnedHTTPSConnectionPool


class PinnedAntiSSRFAdapter(HTTPAdapter):
    """Requests HTTPAdapter pinning each TCP socket to an anti-SSRF-validated IP."""

    def __init__(self, *, allow_loopback: bool = False, **kwargs: Any) -> None:
        self._allow_loopback = allow_loopback
        super().__init__(**kwargs)

    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any) -> None:
        http_pool_cls, https_pool_cls = _build_pinned_pool_classes(self._allow_loopback)
        pm = PoolManager(num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs)
        pm.pool_classes_by_scheme = {"http": http_pool_cls, "https": https_pool_cls}
        self.poolmanager = pm


class SafeHTTPClient:
    """Anti-SSRF HTTP client (`trust_env=False`, manual redirects <= 3, streaming size cap)."""

    def __init__(
        self,
        *,
        allow_insecure_http: bool = False,
        allow_loopback: bool = False,
        connect_timeout_s: float = 10.0,
        read_timeout_s: float = 20.0,
        max_redirects: int = 3,
        user_agent: str = "ckanext-odkn-ingest/0.1.0",
        session: requests.Session | None = None,
    ) -> None:
        self.allow_insecure_http = allow_insecure_http
        self.allow_loopback = allow_loopback
        self.connect_timeout_s = min(max(1.0, float(connect_timeout_s)), 30.0)
        self.read_timeout_s = min(max(1.0, float(read_timeout_s)), 30.0)
        self.max_redirects = max(0, int(max_redirects))
        self.user_agent = user_agent

        if session is not None:
            self._session = session
            self._session.trust_env = False
        else:
            sess = requests.Session()
            sess.trust_env = False
            adapter = PinnedAntiSSRFAdapter(allow_loopback=allow_loopback)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            self._session = sess

    @property
    def session(self) -> requests.Session:
        return self._session

    def close(self) -> None:
        self._session.close()

    def fetch_bytes(
        self,
        url: str,
        *,
        max_bytes: int,
        etag: str | None = None,
        expected_sha256: str | None = None,
        allow_404: bool = False,
    ) -> FetchResult:
        """Fetch `url` enforcing anti-SSRF checks on every redirect, hard byte cap, and SHA-256."""
        current_url = url.strip()
        headers: dict[str, str] = {"User-Agent": self.user_agent}
        if etag:
            headers["If-None-Match"] = etag

        for _hop in range(self.max_redirects + 1):
            parsed = validate_url_syntax(
                current_url,
                allow_insecure_http=self.allow_insecure_http,
                allow_loopback=self.allow_loopback,
            )
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            resolve_and_validate_host_ips(
                parsed.hostname or "",
                port,
                allow_loopback=self.allow_loopback,
            )

            try:
                resp = self._session.get(
                    current_url,
                    headers=headers,
                    timeout=(self.connect_timeout_s, self.read_timeout_s),
                    allow_redirects=False,
                    stream=True,
                )
            except SSRFError:
                raise
            except requests.RequestException as exc:
                # Unwrap SSRFError raised inside the custom dialer
                cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
                if isinstance(cause, SSRFError):
                    raise cause from exc
                raise HTTPTransportError(f"HTTP request failed for {current_url}: {exc}", is_transport=True) from exc

            try:
                status = int(resp.status_code)
                if status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        raise HTTPTransportError(
                            f"Redirect ({status}) missing Location header for {current_url}",
                            status_code=status,
                            is_transport=False,
                        )
                    current_url = urllib.parse.urljoin(current_url, location.strip())
                    continue

                if status == 304:
                    return FetchResult(
                        status_code=304,
                        raw_bytes=b"",
                        etag=resp.headers.get("ETag") or etag,
                        sha256="",
                        bytes_fetched=0,
                        final_url=current_url,
                    )

                if status == 404 and allow_404:
                    return FetchResult(
                        status_code=404,
                        raw_bytes=b"",
                        etag=None,
                        sha256="",
                        bytes_fetched=0,
                        final_url=current_url,
                    )

                if status >= 500:
                    raise HTTPTransportError(
                        f"Upstream HTTP {status} for {current_url}",
                        status_code=status,
                        is_transport=True,
                    )
                if status >= 400:
                    raise HTTPTransportError(
                        f"Upstream HTTP {status} for {current_url}",
                        status_code=status,
                        is_transport=False,
                    )

                chunks: list[bytes] = []
                total = 0
                hasher = hashlib.sha256()
                for chunk in resp.iter_content(chunk_size=65_536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise HTTPTransportError(
                            f"Response from {current_url} exceeded max_bytes={max_bytes}",
                            status_code=status,
                            is_transport=False,
                        )
                    hasher.update(chunk)
                    chunks.append(chunk)

                raw = b"".join(chunks)
                actual_sha = hasher.hexdigest()
                if expected_sha256:
                    exp = expected_sha256.strip().lower()
                    if actual_sha != exp:
                        raise HTTPTransportError(
                            f"SHA-256 mismatch for {current_url}: expected {exp}, got {actual_sha}",
                            status_code=status,
                            is_transport=False,
                        )

                return FetchResult(
                    status_code=status,
                    raw_bytes=raw,
                    etag=resp.headers.get("ETag"),
                    sha256=actual_sha,
                    bytes_fetched=total,
                    final_url=current_url,
                    content_type=str(resp.headers.get("Content-Type") or ""),
                    content_disposition=str(resp.headers.get("Content-Disposition") or ""),
                )
            finally:
                resp.close()

        raise HTTPTransportError(
            f"Too many redirects (>{self.max_redirects}) fetching {url}",
            is_transport=False,
        )
