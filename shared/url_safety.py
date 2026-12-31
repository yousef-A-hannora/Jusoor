"""Pinned, bounded HTTP access for URLs supplied by users or discovered on the web.

Every redirect is handled as a new request. DNS is resolved once per hop, all
answers must be public, and the socket connects to one of those exact answers
while HTTP Host and TLS SNI/certificate checks retain the URL hostname.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import http.client
import ipaddress
import re
import socket
import ssl
import zlib
from dataclasses import dataclass
from collections.abc import Callable
from urllib.parse import urljoin, urlsplit, urlunsplit


MAX_REDIRECTS = 5
DEFAULT_TIMEOUT = 15.0
DEFAULT_MAX_BYTES = 2_000_000
_METADATA_HOSTS = {
    "metadata", "metadata.google.internal", "metadata.google", "instance-data",
    "instance-data.ec2.internal", "metadata.azure.internal",
}
_REDIRECTS = {301, 302, 303, 307, 308}
_DNS_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="url-safety-dns")
_DNS_TIMEOUT = 5.0
_SPECIAL_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "::/128", "::1/128", "64:ff9b:1::/48", "100::/64", "2001::/23", "2001:db8::/32",
    "2002::/16", "fc00::/7", "fe80::/10", "ff00::/8",
))


class UnsafeURL(ValueError):
    """URL is malformed or does not identify an allowed public HTTP endpoint."""


class FetchLimitError(ValueError):
    """Response exceeded a configured transfer or decompressed-size limit."""


@dataclass(frozen=True)
class SafeResponse:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def text(self) -> str:
        charset = "utf-8"
        content_type = self.headers.get("content-type", "")
        for item in content_type.split(";")[1:]:
            key, _, value = item.strip().partition("=")
            if key.lower() == "charset" and value.strip('" '):
                charset = value.strip('" ')
                break
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")

    def json(self):
        import json
        return json.loads(self.body)


def _public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if any(address.version == network.version and address in network for network in _SPECIAL_NETWORKS):
        return False
    return bool(address.is_global) and not any((
        address.is_private, address.is_loopback, address.is_link_local,
        address.is_reserved, address.is_multicast, address.is_unspecified,
    ))


def validate_url(url: str, *, resolve: bool = True) -> tuple[str, str, int, tuple[str, ...]]:
    """Normalize an HTTP URL and optionally resolve only globally routable addresses."""
    try:
        parsed = urlsplit(str(url).strip())
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise UnsafeURL("invalid_url") from exc
    if scheme not in ("http", "https") or not host:
        raise UnsafeURL("only_http_https_allowed")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeURL("url_credentials_blocked")
    host = host.rstrip(".").lower()
    if not host or host in _METADATA_HOSTS or host.endswith(".metadata.google.internal"):
        raise UnsafeURL("metadata_host_blocked")
    port = port or (443 if scheme == "https" else 80)
    if port not in (80, 443):
        raise UnsafeURL("url_port_blocked")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is None:
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise UnsafeURL("invalid_hostname") from exc
        if len(host) > 253 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
            raise UnsafeURL("invalid_hostname")
    if literal is not None:
        addresses = (str(literal),)
        if not _public_ip(addresses[0]):
            raise UnsafeURL("non_public_address_blocked")
    elif not resolve:
        addresses = ()
    else:
        try:
            future = _DNS_POOL.submit(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
            infos = future.result(timeout=_DNS_TIMEOUT)
        except FutureTimeout as exc:
            raise UnsafeURL("dns_resolution_timeout") from exc
        except OSError as exc:
            raise UnsafeURL("dns_resolution_failed") from exc
        addresses = tuple(dict.fromkeys(info[4][0] for info in infos))
    if resolve and (not addresses or not all(_public_ip(address) for address in addresses)):
        raise UnsafeURL("non_public_address_blocked")
    hostname = f"[{host}]" if ":" in host else host
    netloc = hostname + (f":{port}" if port != (443 if scheme == "https" else 80) else "")
    normalized = urlunsplit((scheme, netloc, parsed.path or "/", parsed.query, ""))
    return normalized, host, port, addresses


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self.address = address

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)


class _PinnedHTTPSConnection(_PinnedHTTPConnection):
    def connect(self):
        raw = socket.create_connection((self.address, self.port), self.timeout)
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


def _read_limited(response, max_bytes: int) -> bytes:
    length = response.getheader("Content-Length")
    if length:
        try:
            if int(length) > max_bytes:
                raise FetchLimitError("response_too_large")
        except ValueError:
            pass
    result = bytearray()
    while True:
        chunk = response.read(min(65536, max_bytes + 1 - len(result)))
        if not chunk:
            break
        result.extend(chunk)
        if len(result) > max_bytes:
            raise FetchLimitError("response_too_large")
    return bytes(result)


def _decompress_bounded(body: bytes, encoding: str, max_bytes: int) -> bytes:
    encoding = encoding.strip().lower()
    if encoding in ("", "identity"):
        if len(body) > max_bytes:
            raise FetchLimitError("response_too_large")
        return body
    if encoding == "gzip":
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decoder = zlib.decompressobj()
    else:
        raise ValueError("unsupported_content_encoding")
    out = bytearray()
    for offset in range(0, len(body), 65536):
        out.extend(decoder.decompress(body[offset:offset + 65536], max_bytes + 1 - len(out)))
        if len(out) > max_bytes or decoder.unconsumed_tail:
            raise FetchLimitError("decompressed_response_too_large")
    out.extend(decoder.flush(max_bytes + 1 - len(out)))
    if len(out) > max_bytes:
        raise FetchLimitError("decompressed_response_too_large")
    return bytes(out)


def fetch(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    expected_content_types: tuple[str, ...] | None = None,
    max_redirects: int = MAX_REDIRECTS,
    redirect_validator: Callable[[str], None] | None = None,
) -> SafeResponse:
    """Fetch one bounded response through pinned sockets, validating every redirect."""
    current = url
    req_headers = {"Accept-Encoding": "gzip, deflate", **(headers or {})}
    req_method = method.upper()
    req_body = body
    for hop in range(max_redirects + 1):
        normalized, host, port, addresses = validate_url(current)
        parsed = urlsplit(normalized)
        connection_type = _PinnedHTTPSConnection if parsed.scheme == "https" else _PinnedHTTPConnection
        error = None
        response = None
        connection = None
        for address in addresses:
            connection = connection_type(host, port, address, timeout)
            try:
                target = parsed.path or "/"
                if parsed.query:
                    target += "?" + parsed.query
                connection.request(req_method, target, body=req_body, headers=req_headers)
                response = connection.getresponse()
                break
            except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                error = exc
                if connection:
                    connection.close()
        if response is None:
            raise OSError("safe_url_connection_failed") from error
        try:
            response_headers = {key.lower(): value for key, value in response.getheaders()}
            status = int(response.status)
            if status in _REDIRECTS and response_headers.get("location"):
                if hop >= max_redirects:
                    raise UnsafeURL("too_many_redirects")
                current = urljoin(normalized, response_headers["location"])
                if redirect_validator is not None:
                    redirect_validator(current)
                # Never forward credentials across an origin transition.
                req_headers = {k: v for k, v in req_headers.items() if k.lower() not in ("authorization", "cookie", "proxy-authorization")}
                if status == 303 or (status in (301, 302) and req_method == "POST"):
                    req_method, req_body = "GET", None
                continue
            content_type = response_headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if expected_content_types is not None and not any(
                content_type == allowed or (allowed.endswith("/*") and content_type.startswith(allowed[:-1]))
                for allowed in expected_content_types
            ):
                raise ValueError("unexpected_content_type")
            raw = _read_limited(response, max_bytes)
            decoded = _decompress_bounded(raw, response_headers.get("content-encoding", ""), max_bytes)
            return SafeResponse(normalized, status, response_headers, decoded)
        finally:
            connection.close()
    raise UnsafeURL("too_many_redirects")


__all__ = ["DEFAULT_MAX_BYTES", "DEFAULT_TIMEOUT", "FetchLimitError", "SafeResponse", "UnsafeURL", "fetch", "validate_url"]
