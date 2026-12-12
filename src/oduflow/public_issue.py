"""Deliver a document that oduflow.dev publishes as a public GitHub issue.

Shared by ``submit_upgrade_experience`` and ``submit_agent_feedback``. The
receiver publishes the issue while the request is open and answers with its
URL, or with ``queued`` when GitHub is unavailable; repeating the same bytes
with the same Idempotency-Key later returns the link.

Result ``status`` values:

- ``published`` — ``receipt`` and, normally, ``issue_url``.
- ``queued`` — accepted; the issue appears later. Repeat to get the link.
- ``rate_limited`` — ``retry_at`` (epoch seconds).
- ``rejected`` — the request needs a correction; ``error`` names the code.
- ``retryable`` / ``invalid_response`` — repeat later with the same key.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

# The receiver's own body limit. GitHub's issue limit is checked server side.
MAX_BODY_BYTES = 65536
# The receiver may publish to GitHub (and reconcile a retried job) before it
# answers, so allow well beyond a single GitHub round trip.
TIMEOUT = 30
_ISSUE_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/issues/\d+")
_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def new_key() -> str:
    return str(uuid.uuid4())


def _receipt(raw: bytes, http_status: int) -> dict[str, Any]:
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("receipt")
    status = value.get("status")
    keys = {"receipt_id", "received_at", "status"}
    if http_status == 202:
        if status != "queued" or set(value) != keys:
            raise ValueError("receipt")
    elif status != "published" or not keys <= set(value) <= keys | {"issue_url"}:
        raise ValueError("receipt")
    if str(uuid.UUID(value["receipt_id"])) != value["receipt_id"]:
        raise ValueError("receipt")
    stamp = value["received_at"]
    if not isinstance(stamp, str) or not _STAMP.fullmatch(stamp):
        raise ValueError("receipt")
    datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    url = value.get("issue_url")
    if url is not None and not (isinstance(url, str) and _ISSUE_URL.fullmatch(url)):
        raise ValueError("receipt")
    return value


def _error(raw: bytes) -> dict[str, str]:
    """The receiver's error code and field, when they look like ours."""
    try:
        error = json.loads(raw.decode("utf-8"))["error"]
        code, field = error.get("code"), error.get("field")
    except (ValueError, KeyError, TypeError, AttributeError):
        return {}
    result = {}
    if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code):
        result["error"] = code
    if isinstance(field, str) and re.fullmatch(r"[\w.\[\]]{1,120}", field):
        result["field"] = field
    return result


def post(endpoint: str, body: str, key: str, version: str) -> dict[str, Any]:
    """POST ``body`` once. Never raises for transport or HTTP failures."""
    from oduflow.telemetry import SHARED_TOKEN

    data = body.encode()
    if len(data) > MAX_BODY_BYTES:
        return {"status": "rejected", "error": "body_too_large"}
    headers = {
        "Content-Type": "application/json",
        "Idempotency-Key": key,
        # A branded UA avoids edge bot-protection rules that block the
        # default ``Python-urllib/x.y`` signature (Cloudflare error 1010).
        "User-Agent": f"oduflow/{version}".rstrip("/"),
    }
    if SHARED_TOKEN:
        headers["X-Oduflow-Telemetry"] = SHARED_TOKEN
    req = Request(endpoint, data=data, headers=headers, method="POST")
    try:
        with build_opener(_NoRedirect()).open(req, timeout=TIMEOUT) as response:
            code = response.status
            if code not in (200, 201, 202):
                return {"status": "invalid_response", "http_status": code}
            raw = response.read(4097)
        if len(raw) > 4096:
            return {"status": "invalid_response"}
        receipt = _receipt(raw, code)
        result: dict[str, Any] = {"status": receipt["status"], "receipt": receipt}
        if receipt.get("issue_url"):
            result["issue_url"] = receipt["issue_url"]
        return result
    except HTTPError as exc:
        with exc:
            code = exc.code
            try:
                detail = _error(exc.read(4097)) if code < 500 else {}
            except (OSError, HTTPException):
                detail = {}
            if code == 429:
                value = exc.headers.get("Retry-After", "")
                try:
                    until = (
                        time.time() + int(value)
                        if value.isascii() and value.isdigit()
                        else parsedate_to_datetime(value).timestamp()
                    )
                except (ValueError, TypeError, OverflowError):
                    until = time.time() + 60
                return {
                    "status": "rate_limited",
                    "retry_at": until,
                    "http_status": code,
                }
            return {
                "status": "rejected"
                if code in (400, 403, 409, 413, 415, 422)
                else "retryable",
                "http_status": code,
                **detail,
            }
    except (OSError, HTTPException):
        return {"status": "retryable"}
    except (ValueError, AttributeError, TypeError, RecursionError):
        return {"status": "invalid_response"}
