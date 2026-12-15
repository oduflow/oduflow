"""The chat keeps the current conversation usable after a failed switch."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_CHAT_JS = (
    Path(__file__).parents[1] / "src" / "oduflow" / "templates" / "static" / "chat.js"
)

_HARNESS = """
global.window = {};
global.document = {
  createElement: function () { return { className: '', textContent: '' }; }
};
%(chat)s
var t = window.__chatSessionTest;
function makeInst(closeOnFailure) {
  var messages = {
    lines: [], scrollTop: 0, scrollHeight: 0,
    appendChild: function (node) { this.lines.push(node.textContent); }
  };
  var inst = {
    el: { querySelector: function (sel) { return sel === '.chat-messages' ? messages : null; } },
    messages: messages,
    status: 'ready', busy: false, sessionId: 'old', cwd: '/work',
    attachments: [], permissions: [], pill: null,
    client: {
      closed: false,
      respondPermission: function () {},
      newSession: function () {
        if (closeOnFailure) inst.client.closed = true;
        return Promise.reject(new Error('agent refused'));
      }
    }
  };
  return inst;
}
var kept = makeInst(false);
var closed = makeInst(true);
t.startNewConversation(kept);
t.startNewConversation(closed);
setTimeout(function () {
  process.stdout.write(JSON.stringify({
    kept: {
      sessionId: kept.sessionId, status: kept.status,
      canSend: !!t.canSend(kept), lines: kept.messages.lines
    },
    closed: {
      sessionId: closed.sessionId, status: closed.status, canSend: !!t.canSend(closed)
    }
  }));
}, 0);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_failed_new_conversation_keeps_the_current_one_usable():
    """A failed newSession left the status at 'error'. canSend needs 'ready',
    so Send stayed disabled although the current conversation still worked."""
    body, separator, trailer = _CHAT_JS.read_text(encoding="utf-8").rpartition("})();")
    assert separator
    chat = (
        body
        + "\nwindow.__chatSessionTest = {"
        + " startNewConversation: startNewConversation, canSend: canSend };\n"
        + separator
        + trailer
    )
    result = subprocess.run(
        ["node", "-"],
        input=_HARNESS % {"chat": chat},
        text=True,
        capture_output=True,
        check=True,
    )
    state = json.loads(result.stdout)

    assert state["kept"] == {
        "sessionId": "old",
        "status": "ready",
        "canSend": True,
        "lines": [
            "agent refused",
            "Could not start a new conversation. Kept the current one.",
        ],
    }
    # A closed connection cannot reach the agent, so nothing is restored.
    assert state["closed"] == {"sessionId": None, "status": "error", "canSend": False}
