"""SSRF guards for outbound requests built from user-supplied URLs.

Used by the git remote validation and the import-from-Odoo path so the server
cannot be tricked into connecting to loopback, the cloud metadata endpoint
(169.254.169.254), or — for clearly-external operations — internal RFC1918
hosts.

Use safe_urlopen for user-directed HTTP. A standalone address check
does not protect a subsequent, independent DNS lookup.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlparse

from oduflow.errors import FlowError


class BlockedURLError(FlowError):
    """The URL resolves to a network location that is not allowed."""


def _is_blocked(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool
) -> bool:
    # Never-legitimate remote targets, blocked even for internal git hosts.
    if (
        ip.is_loopback
        or ip.is_link_local  # includes 169.254.169.254 cloud metadata
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
    ):
        return True
    # RFC1918 / ULA private ranges: blocked unless the caller opts in (internal
    # git servers are a legitimate use case; importing a DB from a URL is not).
    if not allow_private and ip.is_private:
        return True
    return False


def assert_allowed_host(hostname: str | None, *, allow_private: bool = False) -> None:
    """Raise BlockedURLError if hostname resolves to a disallowed address."""
    if not hostname:
        raise BlockedURLError("URL has no host component.")

    try:
        candidates = [ipaddress.ip_address(hostname)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(hostname, None)
        except socket.gaierror as exc:
            raise BlockedURLError(f"Cannot resolve host '{hostname}': {exc}") from exc
        candidates = [ipaddress.ip_address(info[4][0]) for info in infos]

    for ip in candidates:
        if _is_blocked(ip, allow_private=allow_private):
            raise BlockedURLError(
                f"Host '{hostname}' resolves to a blocked address ({ip}); "
                "refusing the request to prevent SSRF."
            )


def assert_allowed_url(
    url: str, *, require_https: bool = False, allow_private: bool = False
) -> None:
    """Validate the scheme and resolve-check the host of an outbound URL."""
    parsed = urlparse(url)
    if require_https and parsed.scheme != "https":
        raise BlockedURLError(
            f"URL must use https:// (got {parsed.scheme or 'unknown'}://)."
        )
    assert_allowed_host(parsed.hostname, allow_private=allow_private)


def _connect_checked(
    address: tuple[str, int],
    timeout: float,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    """Connect only to a numeric address returned by the validated lookup."""
    host, port = address
    candidates = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for _, _, _, _, sockaddr in candidates:
        ip = ipaddress.ip_address(sockaddr[0])
        if _is_blocked(ip, allow_private=True):
            raise BlockedURLError("The HTTP destination is not allowed.")
    last_error = OSError("No usable addresses for HTTP destination")
    for family, kind, proto, _, sockaddr in candidates:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise last_error


def safe_urlopen(
    req: urllib.request.Request,
    *,
    timeout: float,
    context: ssl.SSLContext | None = None,
    trusted_origin: bool = False,
) -> http.client.HTTPResponse:
    """One HTTP(S) request, bypassing proxies and refusing all redirects.

    trusted_origin is reserved for the configured Odoo endpoint in port
    routing mode, which can legitimately resolve to loopback. Keep the
    original hostname for HTTPS certificate verification and SNI.
    """
    parsed = urlparse(req.full_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
    ):
        raise BlockedURLError("Expected an HTTP(S) URL without user information.")
    connection: http.client.HTTPConnection
    if parsed.scheme == "https":
        connection = http.client.HTTPSConnection(
            parsed.hostname, parsed.port, timeout=timeout, context=context
        )
    else:
        connection = http.client.HTTPConnection(
            parsed.hostname, parsed.port, timeout=timeout
        )
    if not trusted_origin:
        # HTTPConnection's per-instance connector is also used by HTTPSConnection.
        setattr(connection, "_create_connection", _connect_checked)
    try:
        connection.request(
            req.get_method(),
            req.selector,
            body=req.data,
            headers={**dict(req.header_items()), "Connection": "close"},
        )
        response = connection.getresponse()
    except BaseException:
        connection.close()
        raise
    # Hand the socket to the response, as http.client does for a reply with
    # Connection: close. Closing the connection would also close the reply
    # of a server that keeps the connection alive, so its body reads empty.
    sock, connection.sock = connection.sock, None
    if sock is not None:
        sock.close()
    if not 200 <= response.status < 300:
        raise urllib.error.HTTPError(
            req.full_url, response.status, response.reason, response.headers, response
        )
    return response
