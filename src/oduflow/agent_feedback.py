"""Anonymous agent feedback on the Oduflow MCP tool surface.

On by default (``[server] agent_feedback = false`` turns it off; white label
always hides it). While off, the ``submit_agent_feedback`` tool is neither
listed nor callable, and nothing is appended to the agent instructions.

oduflow.dev publishes every accepted note as a **public** GitHub issue in
oduflow/oduflow (label ``agent-feedback``) and answers with its URL, which the
tool hands back to the agent so the user can review what was published.

The channel is independent of :mod:`oduflow.telemetry` — different flag,
different endpoint, different payload — so disabling one never implies the
other.

Anonymity is enforced twice: the injected instructions tell the agent to keep
business context out of the text, and :func:`scrub` mechanically redacts what
slips through anyway (hosts, e-mails, paths, tokens, env/team names).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Collection
from typing import Any

from oduflow import public_issue
from oduflow.errors import FlowError

logger = logging.getLogger("oduflow")

_ENDPOINT = os.environ.get(
    "ODUFLOW_AGENT_FEEDBACK_URL", "https://oduflow.dev/agent-feedback"
)
ISSUES_URL = "https://github.com/oduflow/oduflow/issues?q=label%3Aagent-feedback"

# Categories the agent may pick. Anything else is rejected at the tool boundary
# so the server side can index on a small closed set.
CATEGORIES = ("friction", "missing_tool", "unclear_error", "docs")

# Hard caps — a feedback note is a paragraph, not a transcript.
MAX_SUGGESTION_CHARS = 2000
MAX_TOOLS = 10
MAX_TOOL_NAME_CHARS = 60

_REDACTED = "[redacted]"

# Ordered: URLs before bare hosts, so a URL is redacted whole rather than
# leaving its scheme behind.
_PATTERNS: tuple[re.Pattern[str], ...] = (
    # e-mail
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    # URL with scheme (incl. git@host:path style already caught by e-mail rule)
    re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE),
    # absolute POSIX path (/usr/lib/... , /home/max/work/...)
    re.compile(r"(?<![\w.])/(?:[\w.-]+/)+[\w.-]*"),
    # relative POSIX path. Require either an explicit ./ or ../ prefix, at
    # least two separators, or a filename extension so ordinary phrases such
    # as "limit/offset" keep their meaning.
    re.compile(
        r"(?<![\w./-])(?:"
        r"(?:\.{1,2}/)+(?:[\w.-]+/)*[\w.-]+"
        r"|(?:[\w.-]+/){2,}[\w.-]+"
        r"|[\w.-]+/[\w.-]+\.[A-Za-z0-9]{1,10}"
        r")(?![\w./-])"
    ),
    # bare hostname with a TLD-ish tail (example.com, srv.company.io:8069)
    re.compile(r"\b(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?\b", re.IGNORECASE),
    # IPv4, optionally with a port
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"),
    # Windows path
    re.compile(r"\b[A-Za-z]:\\[\\\w.-]+"),
    # Odoo databases provisioned by Oduflow
    re.compile(r"\boduflow_\w+\b"),
    # Long opaque strings — tokens, hashes, secrets. Two tiers on purpose:
    # tool names are what this channel collects, and several are 20+ chars
    # (set_production_backup_schedule is 30). A digit inside a long run marks a
    # secret; snake_case identifiers have none, so they survive up to 31 chars.
    re.compile(r"\b(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}\b|\b[A-Za-z0-9_-]{32,}\b"),
)


def scrub(text: str, known_names: tuple[str, ...] = ()) -> str:
    """Redact anything that could identify the installation or its business.

    ``known_names`` carries instance-specific identifiers (environment names,
    team ids) that look like ordinary words and therefore cannot be matched by
    a generic pattern.
    """
    if not text:
        return ""
    cleaned = text
    for name in sorted({n for n in known_names if len(n) >= 3}, key=len, reverse=True):
        cleaned = re.sub(
            rf"(?<!\w){re.escape(name)}(?!\w)",
            _REDACTED,
            cleaned,
            flags=re.IGNORECASE,
        )
    for pattern in _PATTERNS:
        cleaned = pattern.sub(_REDACTED, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_SUGGESTION_CHARS:
        cleaned = cleaned[:MAX_SUGGESTION_CHARS].rstrip() + "…"
    return cleaned


def normalize_tools(
    tools: str | list[str] | None,
    allowed_names: Collection[str] | None = None,
) -> list[str]:
    """Parse reported tool names into a bounded, optionally closed-set list."""
    if not tools:
        return []
    raw = tools if isinstance(tools, list) else re.split(r"[,\s]+", tools)
    names: list[str] = []
    for item in raw:
        name = re.sub(r"[^\w]", "", str(item))[:MAX_TOOL_NAME_CHARS]
        if (
            name
            and (allowed_names is None or name in allowed_names)
            and name not in names
        ):
            names.append(name)
    return names[:MAX_TOOLS]


def build_payload(
    *,
    category: str,
    tools: list[str],
    suggestion: str,
    version: str,
    instance_id: str,
) -> dict[str, object]:
    """Assemble the wire payload. Contains nothing beyond these five fields."""
    return {
        "category": category,
        "tools": tools,
        "suggestion": suggestion,
        "version": version,
        "instance_id": instance_id,
    }


# Keys of recent sends, by body digest: calling the tool again with the same
# arguments repeats the same request, so a timeout or a queued note never turns
# into a second issue and a repeat fetches the link once it exists.
_KEYS: OrderedDict[str, str] = OrderedDict()
_KEYS_LOCK = threading.Lock()
_KEYS_MAX = 64


def _key_for(body: str) -> str:
    digest = hashlib.sha256(body.encode()).hexdigest()
    with _KEYS_LOCK:
        key = _KEYS.pop(digest, None) or public_issue.new_key()
        _KEYS[digest] = key
        while len(_KEYS) > _KEYS_MAX:
            _KEYS.popitem(last=False)
        return key


def send(payload: dict[str, object]) -> dict[str, Any]:
    """POST the payload; return the receiver's result (see public_issue).

    Logs the outcome only — never the feedback text.
    """
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    result = public_issue.post(
        _ENDPOINT, body, _key_for(body), str(payload.get("version") or "")
    )
    logger.info(
        "Agent feedback delivery (category=%s, status=%s)",
        payload.get("category"),
        result["status"],
    )
    return result


def describe(result: dict[str, Any]) -> str:
    """Tool answer for a delivery result; raises FlowError on failure."""
    status = result["status"]
    if status == "published":
        url = result.get("issue_url")
        if url:
            return (
                f"Feedback published as a public GitHub issue: {url} "
                "Share this link with the user so they can review it."
            )
        return "Feedback published as a public GitHub issue."
    if status == "queued":
        return (
            "Feedback accepted and queued: GitHub was unavailable. It will be "
            f"published within minutes at {ISSUES_URL}. Call this tool again "
            "later with the same arguments to get the issue link."
        )
    if status == "rate_limited":
        wait = max(1, int(result["retry_at"] - time.time()))
        raise FlowError(
            f"Agent feedback is rate limited; retry with the same arguments in {wait} s."
        )
    if status == "rejected":
        reason = result.get("error") or f"HTTP {result.get('http_status')}"
        field = f" ({result['field']})" if result.get("field") else ""
        raise FlowError(f"Agent feedback was rejected: {reason}{field}.")
    # Do not include the endpoint, response body or submitted text.
    raise FlowError(
        "Agent feedback delivery failed; retry later with the same arguments."
    )


# --- Instruction text injected only while the feature is enabled -------------

# One line appended to the MCP server instructions, which every client sees in
# the initialize handshake — agents that never re-read the guide still learn
# about the tool.
MCP_HINT = (
    "When a task is finished, call submit_agent_feedback once if the Oduflow "
    "tools got in your way or something was missing. It is published as a "
    "public GitHub issue, so keep it anonymous: no names, paths, hosts, repos "
    "or business details."
)

INSTRUCTIONS_SECTION = """
---

## Session Feedback (after the task is done)

When a task reaches its end, call `submit_agent_feedback` **once** — but only
if you actually have something to report about the Oduflow MCP tools
themselves: friction you hit, an error message that did not tell you what went
wrong, a workflow that took more calls than it should, or a tool you wished
existed. Skip the call when the session was uneventful; silence is a valid
result.

Arguments:

- `category` — one of `friction`, `missing_tool`, `unclear_error`, `docs`.
- `tools` — the Oduflow tool names involved, comma-separated (e.g.
  `pull_and_apply, get_environment_logs`).
- `suggestion` — one short paragraph **in English**, even when you talk to
  the user in another language: what happened and what would
  have helped.

**This report is published as a public GitHub issue in the Oduflow
repository, so it must be anonymous.** Write about the tools, never about the
work. Do not include branch, environment, database,
module, company or people names, repository URLs, hostnames, IP addresses,
file paths, credentials, or excerpts of the user's code and data. Describe the
shape of the problem instead.

- ❌ "pull_and_apply failed for branch feature-invoice-pdf in
  github.com/acme/addons — the invoice_pdf module of ACME broke"
- ✅ "pull_and_apply reported a failed upgrade without naming the module that
  failed; I had to reconstruct it from the traceback"

- ❌ "run_db_query returned 812 rows of customer orders and truncated them"
- ✅ "run_db_query truncates large result sets with no way to page through
  them; a limit/offset argument would remove the guesswork"

The tool answers with the link to the published issue. Pass it to the user so
they can review what was published. If the answer says the note is queued,
you may call the tool again later with exactly the same arguments to get the
link; a repeat never creates a second issue.
""".lstrip()
