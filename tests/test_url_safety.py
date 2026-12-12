"""Tests for the SSRF guard (issue #45)."""

import pytest

from oduflow.url_safety import (
    BlockedURLError,
    assert_allowed_host,
    assert_allowed_url,
)


def test_public_ip_allowed():
    assert_allowed_host("8.8.8.8")
    assert_allowed_host("8.8.8.8", allow_private=True)


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "169.254.169.254", "0.0.0.0", "::1", "224.0.0.1"],
)
def test_never_legitimate_hosts_blocked_even_with_allow_private(host):
    # Loopback, cloud-metadata link-local, unspecified, multicast: blocked even
    # for internal git hosts.
    with pytest.raises(BlockedURLError):
        assert_allowed_host(host, allow_private=True)


@pytest.mark.parametrize("host", ["10.0.0.1", "192.168.1.10", "172.16.5.5"])
def test_private_blocked_by_default(host):
    with pytest.raises(BlockedURLError):
        assert_allowed_host(host)  # allow_private=False


@pytest.mark.parametrize("host", ["10.0.0.1", "192.168.1.10", "172.16.5.5"])
def test_private_allowed_when_opted_in(host):
    # Internal git servers (validate_repo_url passes allow_private=True).
    assert_allowed_host(host, allow_private=True)


def test_require_https():
    with pytest.raises(BlockedURLError, match="https"):
        assert_allowed_url("http://8.8.8.8/x", require_https=True)
    assert_allowed_url("https://8.8.8.8/x", require_https=True)


def test_missing_host():
    with pytest.raises(BlockedURLError):
        assert_allowed_host("")


def test_metadata_url_blocked():
    with pytest.raises(BlockedURLError):
        assert_allowed_url(
            "http://169.254.169.254/latest/meta-data/", allow_private=True
        )


def test_safe_urlopen_rejects_redirect_without_forwarding_body():
    import urllib.error
    import urllib.request
    from unittest.mock import patch

    from oduflow import url_safety

    with patch.object(url_safety.http.client, "HTTPConnection") as constructor:
        connection = constructor.return_value
        response = connection.getresponse.return_value
        response.status = 302
        response.headers = {"Location": "http://other.example.test/"}
        request = urllib.request.Request("http://source.example.test/", data=b"body")
        with pytest.raises(urllib.error.HTTPError) as exc:
            url_safety.safe_urlopen(request, timeout=1)
        assert exc.value.code == 302
        exc.value.close()
        constructor.assert_called_once()
        connection.request.assert_called_once()
        assert connection._create_connection is url_safety._connect_checked


def test_safe_urlopen_reads_body_from_keep_alive_server():
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from oduflow import url_safety

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            body = b'{"result": ["db"]}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/")
        with url_safety.safe_urlopen(request, timeout=5, trusted_origin=True) as resp:
            assert resp.read() == b'{"result": ["db"]}'
    finally:
        server.shutdown()
        server.server_close()


def test_checked_connection_revalidates_all_resolved_addresses_before_dialling():
    import socket
    from unittest.mock import patch

    from oduflow import url_safety

    addresses = [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 80))
        for ip in ("1.1.1.1", "127.0.0.1")
    ]
    with (
        patch.object(socket, "getaddrinfo", return_value=addresses),
        patch.object(socket, "socket") as connect,
        pytest.raises(url_safety.BlockedURLError),
    ):
        url_safety._connect_checked(("source.example.test", 80), timeout=1)
    connect.assert_not_called()
