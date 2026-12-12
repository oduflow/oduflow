"""Behavioral coverage for Agent Chat attachment prompt construction."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_CHAT_JS = (
    Path(__file__).parents[1] / "src" / "oduflow" / "templates" / "static" / "chat.js"
)


def _prompt_scenarios() -> dict[str, list[dict[str, object]]]:
    source = _CHAT_JS.read_text(encoding="utf-8")
    marker = "})();"
    body, separator, trailer = source.rpartition(marker)
    assert separator, "chat.js IIFE terminator not found"
    instrumented = (
        body
        + "\nwindow.__chatPromptTest = { buildPromptBlocks: buildPromptBlocks };\n"
        + separator
        + trailer
    )

    harness = (
        "global.window = {};\n"
        "global.document = {};\n"
        "global.FileReader = function () {};\n"
        "global.FileReader.prototype.readAsDataURL = function (file) {\n"
        "  if (file.fail) { this.onerror(); return; }\n"
        "  this.result = file.dataUrl;\n"
        "  this.onload();\n"
        "};\n" + instrumented + "\n(async function () {\n"
        "  var attachment = {\n"
        "    id: 'abc123',\n"
        "    name: 'pool.png',\n"
        "    path: '/workspace/.oduflow-uploads/main/abc123/pool.png',\n"
        "    uri: 'file:///workspace/.oduflow-uploads/main/abc123/pool.png',\n"
        "    mimeType: 'image/png',\n"
        "    size: 3,\n"
        "    file: { dataUrl: 'data:image/png;base64,aW1n' }\n"
        "  };\n"
        "  var build = window.__chatPromptTest.buildPromptBlocks;\n"
        "  var inline = await build(\n"
        "    { promptCapabilities: { image: true } }, 'Use this image', [attachment]\n"
        "  );\n"
        "  var fallback = await build(\n"
        "    { promptCapabilities: {} }, 'Use this image', [attachment]\n"
        "  );\n"
        "  attachment.file = { fail: true };\n"
        "  var readFailure = await build(\n"
        "    { promptCapabilities: { image: true } }, 'Use this image', [attachment]\n"
        "  );\n"
        "  process.stdout.write(JSON.stringify({ inline, fallback, readFailure }));\n"
        "})().catch(function (error) {\n"
        "  process.stderr.write(String(error && error.stack || error));\n"
        "  process.exit(1);\n"
        "});\n"
    )
    result = subprocess.run(
        ["node", "-"],
        input=harness,
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_inline_image_keeps_resource_link_and_visual_block():
    scenarios = _prompt_scenarios()

    inline = scenarios["inline"]
    assert [block["type"] for block in inline] == ["text", "resource_link", "image"]
    assert inline[1]["uri"] == inline[2]["uri"]
    assert (
        inline[1]["_meta"]["oduflow"]["path"] == inline[2]["_meta"]["oduflow"]["path"]
    )
    assert inline[2]["data"] == "aW1n"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_non_inline_and_failed_image_reads_emit_one_resource_link():
    scenarios = _prompt_scenarios()

    assert [block["type"] for block in scenarios["fallback"]] == [
        "text",
        "resource_link",
    ]
    assert [block["type"] for block in scenarios["readFailure"]] == [
        "text",
        "resource_link",
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
@pytest.mark.parametrize("scenario", ["switch", "new", "stop"])
def test_prompt_cannot_cross_session_or_stop(scenario):
    body, separator, _ = _CHAT_JS.read_text(encoding="utf-8").rpartition("})();")
    harness = (
        """
global.window = {}; global.document = {};
"""
        + body
        + """
var input = {value: 'draft', focus() {}}, send = {}, dispatched = [], builds = [], cancelled = [];
var inst = {
  status:'ready', sessionId: 'original', titled: true, busy: false, attachments: [],
  client: {
    loadSession: () => new Promise(() => {}),
    newSession: () => new Promise(() => {}),
    cancel: id => cancelled.push(id),
    prompt: (id, blocks) => { dispatched.push([id,blocks]); return new Promise(() => {}); }
  },
  el: {querySelector: s => s === '.chat-input' ? input : s === '.chat-send' ? send : null}
};
resetTranscript = addUser = renderPendingAttachments = setComposerError = function() {};
buildPromptBlocks = () => new Promise(resolve => builds.push(resolve));
var scenario = process.argv[2];
if (scenario === 'switch') switchToSession(inst, 'second');
if (scenario === 'new') startNewConversation(inst);
sendPrompt(inst);
if (scenario === 'stop') {
  stopPrompt(inst);
  inst.sessionId = 'second';
  input.value = 'new prompt';
  sendPrompt(inst);
  builds[0]('stale');
  builds[1]('current');
}
setImmediate(() => console.log(JSON.stringify({
  disabled: send.disabled, draft: input.value, busy: inst.busy, builds: builds.length,
  dispatched, cancelled
})));
"""
        + separator
    )
    result = subprocess.run(
        ["node", "-", scenario],
        input=harness,
        text=True,
        capture_output=True,
        check=True,
    )
    state = json.loads(result.stdout)
    assert state["disabled"]
    if scenario == "stop":
        assert state["dispatched"] == [["second", "current"]]
        assert state["cancelled"] == []
        assert state["busy"]
    else:
        assert state["builds"] == 0
        assert state["draft"] == "draft"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_stop_cancels_permissions_but_waits_for_the_running_turn_to_finish():
    body, separator, _ = _CHAT_JS.read_text(encoding="utf-8").rpartition("})();")
    harness = (
        "global.window = {}; global.document = {};\n"
        + body
        + """
const assert = require('node:assert/strict');
let done;
const input = {value: 'draft', focus() {}}, send = {}, replies = [], cancelled = [];
const inst = {
  status:'ready', sessionId: 'original', titled: true, busy: false, attachments: [],
  client: {
    cancel: id => cancelled.push(id),
    respondPermission: (id, value) => replies.push([id, value]),
    prompt: () => new Promise(resolve => done = resolve)
  },
  el: {querySelector: s => s === '.chat-input' ? input : s === '.chat-send' ? send : null}
};
renderPermission = addUser = renderPendingAttachments = setComposerError = function() {};
buildPromptBlocks = () => Promise.resolve([]);
sendPrompt(inst);
setImmediate(() => {
  queuePermission(inst, {requestId:1, params:{}});
  queuePermission(inst, {requestId:2, params:{}});
  stopPrompt(inst);
  stopPrompt(inst);
  queuePermission(inst, {requestId:3, params:{}});
  assert.deepEqual(replies, [[1,null],[2,null],[3,null]]);
  assert.deepEqual(cancelled, ['original']);
  assert.equal(inst.status, 'stopping');
  assert.equal(inst.busy, true);
  input.value = 'next request';
  sendPrompt(inst);
  assert.equal(input.value,'next request');
  done();
  setImmediate(() => {
    assert.equal(inst.status,'ready');
    assert.equal(inst.busy,false);
    assert.equal(send.disabled,false);
    inst.client.closed=true;
    sendPrompt(inst);
    assert.equal(input.value,'next request');
  });
});
"""
        + separator
    )
    subprocess.run(["node", "-"], input=harness, text=True, check=True, timeout=15)
