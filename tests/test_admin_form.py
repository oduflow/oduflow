"""Exercise the shipped console's form and review handlers in Node."""

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node required")


def _run(test: str) -> None:
    page = Path(__file__).parents[1] / "src/oduflow/templates/admin.html"
    script = (
        page.read_text(encoding="utf-8").rsplit("<script>", 1)[1].split("</script>")[0]
    )
    script = script.removesuffix("\nloadState();\n")
    harness = """
const assert = require('node:assert/strict');
const fields = new Map();
function el(id) {
  if (!fields.has(id)) fields.set(id, {
    value: '', setAttribute() {}, closest() { return null; },
    classList: { contains() { return false; }, add() {} }
  });
  return fields.get(id);
}
const document = { getElementById: el, addEventListener() {} };
const window = { addEventListener() {}, matchMedia() { return this; } };
const localStorage = { getItem() { return null; } };
function number(id, value, valid = true) {
  Object.assign(el(id), {
    value, valueAsNumber: value ? Number(value) : NaN,
    validity: { valid, badInput: !valid && !value }
  });
}
"""
    setup = """
STATE = { revision: 'original', values: {}, schema: [] };
renderSection = renderNav = renderBanners = showToast = go = () => {};
"""
    result = subprocess.run(
        ["node", "-"],
        input=harness + script + setup + "\n(async () => {\n" + test + "\n})();\n",
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_form_revision_stays_pinned_until_all_edits_are_gone():
    _run("""
const path = ['server', 'port'];
let requested;
startReview = body => { requested = body; };
draftPut(path, 8001, false);
api = async () => ({ ok: true, revision: 'updated', values: {} });
await loadState();
draftPut(path, 8002, false);
reviewDraft();
assert.equal(requested.revision, 'original');
assert.equal(requested.changes[0].value, 8002);
draftDrop(path);
draftPut(path, 8003, false);
reviewDraft();
assert.equal(requested.revision, 'updated');
""")


def test_existing_range_accepts_exact_numbers_and_blocks_incomplete_drafts():
    _run("""
const path = ['team', '1', 'port_range'], id = fieldId(path);
let submitted;
startReview = body => { submitted = body; };
number(id, '5e4');
number(id + '-end', '65536');
onPorts(id, path);
assert.deepEqual(currentValue(path), [50000, 65536]);
for (const value of ['', '0', '50000.1', '50000.00000000000001', '65536']) {
  number(id, value);
  onPorts(id, path);
  reviewDraft();
  assert.equal(submitted, undefined);
  assert.ok(el(id + '-error').textContent);
}
number(id, '50001');
onPorts(id, path);
reviewDraft();
assert.deepEqual(submitted.changes[0].value, [50001, 65536]);
assert.equal(el(id + '-error').textContent, '');
number(id, '', false);
number(id + '-end', '');
onPorts(id, path);
assert.ok(DRAFT.get(pkey(path)).error);
number(id, '');
onPorts(id, path);
assert.equal(DRAFT.size, 0);
""")


def test_add_team_requires_a_complete_integer_port_range():
    _run("""
_addKind = 'team';
el('add-id').value = 'demo';
el('add-hostname').value = 'demo.example.com';
number('add-p0', '5e4');
for (const value of ['', '50000', '50002.5', '65537']) {
  number('add-p1', value);
  submitAdd();
  assert.equal(DRAFT.size, 0);
  assert.ok(el('add-error').textContent);
}
number('add-p1', '50100');
submitAdd();
assert.deepEqual(currentValue(['team', 'demo']).port_range, [50000, 50100]);
""")


def test_duplicate_environment_names_cannot_replace_a_stored_secret():
    _run("""
const path = ['team', '1', 'agent_env'];
const vars = [{value:'TOKEN'}, {value:' TOKEN '}];
envRows = () => vars.map((key, i) => ({
  querySelectorAll: () => [key, {value:i ? 'other' : '', dataset:{keep:!i}}]
}));
let submitted;
startReview = body => { submitted = body; };
onEnvEdit(path);
reviewDraft();
assert.equal(submitted, undefined);
assert.match(el(fieldId(path) + '-error').textContent, /Duplicate/);
assert.equal(DRAFT.get(pkey(path)).rows.length, 2);
vars[1].value = '__proto__';
onEnvEdit(path);
reviewDraft();
const payload = JSON.parse(JSON.stringify(submitted.changes[0].value));
assert.deepEqual(payload.TOKEN, { keep: true });
assert.equal(payload.__proto__, 'other');
""")


def test_text_only_saves_and_late_history_response():
    _run("""
api = async () => ({ ok: true, diff: '+# correction', changes: [], apply: 'live' });
await startReview({}, 'raw');
assert.equal(el('review-save').disabled, false);
await startReview({}, 'restore');
assert.equal(el('review-save').disabled, false);
api = async () => ({ ok: true, diff: '', changes: [], apply: 'live' });
await startReview({}, 'raw');
assert.equal(el('review-save').disabled, true);
api = async () => ({ ok: true, entries: [] });
SECTION = 'history';
const panel = el('panel');
const pending = renderHistory(panel);
SECTION = 'server';
panel.innerHTML = 'server settings';
await pending;
assert.equal(panel.innerHTML, 'server settings');
""")
