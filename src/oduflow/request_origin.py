"""The public origin a client reached this server on."""

from __future__ import annotations

from starlette.requests import Request


def is_secure_request(request: Request) -> bool:
    """Whether the client sees this connection as HTTPS, honouring a single
    X-Forwarded-Proto hop (first value, case-insensitive), without guessing
    from routing_mode.

    The header is not authenticated, so use this only for what goes back to
    the same client (cookie attributes, links), never for access decisions."""
    if request.url.scheme == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto", "")
    return forwarded.split(",")[0].strip().lower() == "https"


def request_origin(request: Request) -> str:
    """Base URL of the request, without a trailing slash, for links that carry
    a credential.

    Behind a TLS-terminating proxy that Uvicorn does not trust,
    ``request.base_url`` is http://. Such a link would send its credential in
    plaintext before any redirect to https."""
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://") and is_secure_request(request):
        base = "https://" + base[len("http://") :]
    return base
