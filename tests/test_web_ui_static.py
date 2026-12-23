"""Regression tests for dashboard static asset cache versioning."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings
from oduflow.web_ui import mount_web_ui

_DASHBOARD = (
    Path(__file__).parents[1] / "src" / "oduflow" / "templates" / "dashboard.html"
)


def _js_function(source: str, name: str) -> str:
    """Extract one top-level dashboard function for a focused Node harness."""
    start = source.index(f"function {name}(")
    async_start = start - len("async ")
    if async_start >= 0 and source[async_start:start] == "async ":
        start = async_start
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unterminated JavaScript function {name}")


def _js_var(source: str, name: str) -> str:
    """Extract one top-level dashboard variable declaration."""
    start = source.index(f"var {name} = ")
    depth = 0
    for index in range(start, len(source)):
        char = source[index]
        if char in "{[(":
            depth += 1
        elif char in "}])":
            depth -= 1
        elif char == ";" and depth == 0:
            return source[start : index + 1]
    raise AssertionError(f"unterminated JavaScript variable {name}")


def _run_node(source: str) -> dict[str, object]:
    result = subprocess.run(
        ["node", "-"],
        input=source,
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


def _client(tmp_path) -> TestClient:
    settings = Settings(
        base_data_dir=str(tmp_path),
        teams={"1": TeamSettings(team_id="1")},
    )
    app = Starlette()
    mount_web_ui(app, lambda: settings, LockManager())
    return TestClient(app)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_cleanup_requires_preview_image_opt_in_and_prevents_duplicate_confirm():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    source = dashboard.split("var cleanupPreview = null;", 1)[1].split(
        "async function loadStats()", 1
    )[0]
    harness = (
        "var cleanupPreview = null;"
        + source
        + r"""
const assert = require('node:assert/strict');
const fields = {};
global.document = {getElementById: id => fields[id] || (fields[id] = {
  disabled: false, checked: false, textContent: '', setAttribute() {}
})};
var refreshes = 0;
function loadEnvironments() { refreshes++; }
function loadStats() {}
function fmtBytes(n) { return n + ' B'; }
async function readResult(r) { return r; }
const image = {id: 'sha256:' + 'a'.repeat(64), tags: ['<test-image>'], size_bytes: 100};
const requests = [];
let finishCleanup;
let preview = {dry_run: true, images: [image]};
global.fetch = async (url, options) => {
  const body = JSON.parse(options.body);
  requests.push(body);
  if (!body.force) return {ok: true, result: preview};
  return new Promise(resolve => { finishCleanup = resolve; });
};
const noOrphans = {
  orphan_databases: [], orphan_workspaces: [], orphan_ports: [], orphan_roles: [],
  orphan_extra_checkouts: [], orphan_build_jobs: []
};
(async () => {
  await confirmCleanup();
  assert.equal(requests.length, 0);
  await scanCleanup();
  assert.equal(requests[0].force, false);
  assert.equal(fields['cleanup-confirm'].disabled, true);
  assert.equal(fields['cleanup-images'].checked, false);
  assert.match(fields['cleanup-output'].textContent, /<test-image>/);
  fields['cleanup-images'].checked = true;
  updateCleanupConfirm();
  assert.equal(fields['cleanup-confirm'].disabled, false);
  const pending = confirmCleanup();
  await confirmCleanup();
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[1], {
    force: true, orphans: noOrphans, image_ids: [image.id], build_cache: false
  });
  assert.equal(fields['cleanup-confirm'].disabled, true);
  finishCleanup({ok: true, result: {dry_run: false, images: {
    removed: [], skipped: [{id: image.id, reason: 'Now used by a container.'}], errors: []
  }}});
  await pending;
  assert.match(fields['cleanup-output'].textContent, /Now used by a container/);
  assert.equal(fields['cleanup-confirm'].disabled, true);
  assert.equal(refreshes, 1);
  // A fresh scan is required after completion or a lost response.
  await confirmCleanup();
  assert.equal(requests.length, 2);
  // Confirm names exactly the reviewed orphans, so the server removes no others.
  preview = {dry_run: true, orphan_databases: ['oduflow_1_old'], images: [image]};
  await scanCleanup();
  assert.equal(fields['cleanup-images'].checked, false);
  assert.equal(fields['cleanup-confirm'].disabled, false);
  const orphanCleanup = confirmCleanup();
  assert.deepEqual(requests[3], {
    force: true, orphans: {...noOrphans, orphan_databases: ['oduflow_1_old']}, image_ids: [],
    build_cache: false
  });
  finishCleanup({ok: true, result: {dry_run: false, orphan_databases: ['oduflow_1_old'], images: {
    removed: [], skipped: [], errors: []
  }}});
  await orphanCleanup;
  assert.match(fields['cleanup-output'].textContent, /oduflow_1_old/);
  process.stdout.write(JSON.stringify({ok: true}));
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    assert _run_node(harness) == {"ok": True}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_cleanup_offers_build_cache_as_its_own_opt_in():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    source = dashboard.split("var cleanupPreview = null;", 1)[1].split(
        "async function loadStats()", 1
    )[0]
    harness = (
        "var cleanupPreview = null;"
        + source
        + r"""
const assert = require('node:assert/strict');
const fields = {};
global.document = {getElementById: id => fields[id] || (fields[id] = {
  disabled: false, checked: false, textContent: '', setAttribute() {}
})};
function loadEnvironments() {}
function loadStats() {}
function fmtBytes(n) { return n + ' B'; }
async function readResult(r) { return r; }
const image = {id: 'sha256:' + 'a'.repeat(64), tags: ['<test-image>'], size_bytes: 100};
const requests = [];
let preview;
let outcome;
global.fetch = async (url, options) => {
  const body = JSON.parse(options.body);
  requests.push(body);
  return {ok: true, result: body.force ? outcome : preview};
};
const images = () => fields['cleanup-images'];
const cache = () => fields['cleanup-build-cache'];
const confirm = () => fields['cleanup-confirm'];
const output = () => fields['cleanup-output'].textContent;
const sent = () => requests[requests.length - 1];
function toggle(field, checked) { field.checked = checked; updateCleanupConfirm(); }
(async () => {
  // Stale build jobs are a reviewed group like the others.
  preview = {dry_run: true, orphan_build_jobs: ['bld-0123456789ab'], images: [image],
    build_cache: {size_bytes: 500, reclaimable_bytes: 400}};
  await scanCleanup();
  assert.match(output(), /Image build jobs \(1\):\n    - bld-0123456789ab/);
  assert.match(output(), /Docker build cache: 500 B total, 400 B reclaimable\./);
  assert.match(output(), /Select "Remove Docker build cache" to include it\./);
  // Offered on its own, unchecked, whatever the images option says.
  assert.equal(cache().disabled, false);
  assert.equal(cache().checked, false);
  toggle(cache(), true);
  toggle(images(), true);
  toggle(images(), false);
  assert.equal(cache().checked, true);
  // A rescan resets both options.
  toggle(images(), true);
  await scanCleanup();
  assert.equal(images().checked, false);
  assert.equal(cache().checked, false);

  toggle(images(), true);
  toggle(cache(), true);
  outcome = {dry_run: false, orphan_build_jobs: ['bld-0123456789ab'],
    images: {removed: [image.id], skipped: [], errors: []}, build_cache: {reclaimed_bytes: 400}};
  await confirmCleanup();
  assert.equal(sent().build_cache, true);
  assert.deepEqual(sent().image_ids, [image.id]);
  assert.deepEqual(sent().orphans.orphan_build_jobs, ['bld-0123456789ab']);
  assert.match(output(), /Image build jobs \(1\):/);
  assert.match(output(), /Docker build cache removed: 400 B reclaimed\./);
  assert.equal(cache().checked, false);
  assert.equal(cache().disabled, true);

  // Only the build cache: nothing else to remove, with or without unused images.
  for (const unused of [[image], []]) {
    preview = {dry_run: true, images: unused, build_cache: {size_bytes: 500, reclaimable_bytes: 400}};
    await scanCleanup();
    assert.equal(images().disabled, unused.length === 0);
    assert.equal(cache().disabled, false);
    assert.equal(confirm().disabled, true);
    toggle(cache(), true);
    assert.equal(confirm().disabled, false);
    toggle(cache(), false);
    assert.equal(confirm().disabled, true);
    toggle(cache(), true);
    outcome = {dry_run: false, images: {removed: [], skipped: [], errors: []},
      build_cache: {reclaimed_bytes: 400}};
    const before = requests.length;
    await confirmCleanup();
    assert.equal(requests.length, before + 1);
    assert.equal(sent().force, true);
    assert.equal(sent().build_cache, true);
    assert.deepEqual(sent().image_ids, []);
    assert.match(output(), /Docker build cache removed: 400 B reclaimed\./);
  }

  // A failed prune is spelled out, and an untouched cache is not mentioned.
  preview = {dry_run: true, images: [image], build_cache: {size_bytes: 500, reclaimable_bytes: 400}};
  await scanCleanup();
  toggle(cache(), true);
  outcome = {dry_run: false, images: {removed: [], skipped: [], errors: []},
    build_cache: {reclaimed_bytes: 0, error: 'Docker could not remove the build cache.'}};
  await confirmCleanup();
  assert.match(output(), /Error Docker build cache: Docker could not remove the build cache\./);
  await scanCleanup();
  toggle(images(), true);
  outcome = {dry_run: false, images: {removed: [image.id], skipped: [], errors: []}, build_cache: null};
  await confirmCleanup();
  assert.equal(sent().build_cache, false);
  assert.doesNotMatch(output(), /build cache/);

  // Nothing reclaimable, an empty cache, or a failed query: never offered.
  for (const [usage, text] of [
    [{size_bytes: 300, reclaimable_bytes: 0}, /300 B total, 0 B reclaimable\./],
    [{size_bytes: 0, reclaimable_bytes: 0}, /Docker build cache: none found\./],
    [{size_bytes: 0, reclaimable_bytes: 0, error: 'Docker did not report it.'}, /Docker build cache: Docker did not report it\./],
    [undefined, /Docker build cache: none found\./],
  ]) {
    preview = {dry_run: true, images: [], build_cache: usage};
    await scanCleanup();
    assert.match(output(), text);
    assert.doesNotMatch(output(), /Select "Remove Docker build cache"/);
    assert.equal(cache().disabled, true);
    assert.equal(cache().checked, false);
    assert.equal(confirm().disabled, true);
  }
  process.stdout.write(JSON.stringify({ok: true}));
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    assert _run_node(harness) == {"ok": True}


def test_cleanup_modal_offers_the_build_cache_beside_image_removal(tmp_path):
    page = _client(tmp_path).get("/").text
    images = page.index('id="cleanup-images"')
    build_cache = page.index('id="cleanup-build-cache"')
    assert images < build_cache < page.index('id="cleanup-confirm"')
    # Disabled until a scan shows something to remove, and labelled as shared.
    assert re.search(
        r'<input type="checkbox" id="cleanup-build-cache"[^>]* disabled>', page
    )
    assert (
        '<label for="cleanup-build-cache">Remove Docker build cache '
        "(shared by all teams)</label>" in page
    )
    # A sibling row of the images option, not nested under it.
    assert "check-row-nested" not in page


def test_chat_assets_share_one_positive_integer_cache_version(tmp_path):
    client = _client(tmp_path)
    dashboard = client.get("/")
    assert dashboard.status_code == 200

    # chat.js and acp-client.js are an interdependent pair; the dashboard holds
    # ONE shared cache version (CHAT_V) so a single bump busts both at once.
    match = re.search(r"var CHAT_V = '([1-9][0-9]*)'", dashboard.text)
    assert match is not None, "CHAT_V positive integer cache version not found"
    version = match.group(1)

    for filename in ("chat.js", "acp-client.js"):
        # Both assets must reference the shared CHAT_V, not a hardcoded number,
        # so they can never drift out of sync.
        assert re.search(
            rf"/static/{re.escape(filename)}\?v='\s*\+\s*CHAT_V", dashboard.text
        ), f"{filename} does not use the shared CHAT_V cache version"

        versioned = client.get(f"/static/{filename}?v={version}")
        unversioned = client.get(f"/static/{filename}")

        assert versioned.status_code == 200
        assert versioned.headers["content-type"].startswith("application/javascript")
        assert versioned.headers["cache-control"] == "public, max-age=86400"
        assert versioned.content == unversioned.content


def test_environment_metadata_shows_live_mount_path(tmp_path):
    client = _client(tmp_path)
    dashboard = client.get("/")

    assert dashboard.status_code == 200
    assert "env.local_path ? '<span>Live-mount:" in dashboard.text


def test_environment_name_is_copyable(tmp_path):
    dashboard = _client(tmp_path).get("/")

    assert dashboard.status_code == 200
    assert (
        '<span class="branch-name copy-db" role="button" tabindex="0" '
        in dashboard.text
    )
    assert (
        'title="Copy environment name" aria-label="Copy environment name" '
        in dashboard.text
    )
    assert "copyToClipboard(\\'' + escAttr(env.branch)" in dashboard.text


def test_connect_modal_emphasizes_primary_action(tmp_path):
    dashboard = _client(tmp_path).get("/")

    assert dashboard.status_code == 200
    assert (
        '<button class="btn" onclick="closeConnect()">Close</button>' in dashboard.text
    )
    assert (
        '<button class="btn-create" id="connect-submit" '
        'onclick="submitConnect()">Connect</button>' in dashboard.text
    )


def test_dashboard_uses_safe_json_response_reader(tmp_path):
    dashboard = _client(tmp_path).get("/")

    assert dashboard.status_code == 200
    assert re.search(r"await\s+\w+\.json\(\)", dashboard.text) is None
    assert "return r.json()" not in dashboard.text
    assert "[408, 502, 503, 504, 524]" in dashboard.text
    assert "The operation may still be running on the server" in dashboard.text


def test_save_as_template_shows_elapsed_progress(tmp_path):
    dashboard = _client(tmp_path).get("/")

    assert dashboard.status_code == 200
    assert 'id="new-tpl-progress" role="status" aria-live="polite"' in dashboard.text
    assert "Saving database and filestore…" in dashboard.text
    assert 'id="new-tpl-elapsed" aria-hidden="true"' in dashboard.text
    assert "elapsed.textContent = _fmtElapsed" in dashboard.text
    assert "progress.textContent = 'Saving database and filestore" not in dashboard.text
    assert "setBusy(branch, 'Saving template')" in dashboard.text


def test_dynamic_modals_use_the_show_class(tmp_path):
    """P-H15: only .modal-overlay.show has display:flex. Dialogs created with a
    'modal-overlay active' class never rendered — Create/Delete/Restore
    Production were dead and promptDialog's promise never settled."""
    dashboard = _client(tmp_path).get("/")

    assert dashboard.status_code == 200
    assert "modal-overlay active" not in dashboard.text
    assert "'modal-overlay show'" in dashboard.text
    # The dynamically created production modal is Escape-closable like the rest.
    assert "'create-prod-modal':" in dashboard.text


def test_feedback_modal_is_registered_for_escape_key(tmp_path):
    dashboard = _client(tmp_path).get("/")

    assert dashboard.status_code == 200
    assert re.search(r"'feedback-modal':\s*closeFeedbackModal", dashboard.text)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_scoped_preview_filters_environment_data_in_the_browser():
    source = _DASHBOARD.read_text(encoding="utf-8")
    function = "var _loadEnvironmentsSeq = 0;" + _js_function(
        source, "loadEnvironments"
    )
    result = _run_node(
        f"""
        var API = '/api/environments';
        var SCOPED_ENV = 'feature/x';
        var cachedEnvs = [];
        var rendered = [];
        async function fetch() {{ return {{}}; }}
        async function readResult() {{
          return {{ok: true, environments: [
            {{env_name: 'feature/x'}}, {{env_name: 'other'}}
          ]}};
        }}
        function renderEnvironments(envs) {{ rendered = envs; }}
        function showToast() {{}}
        {function}
        loadEnvironments().then(function () {{
          console.log(JSON.stringify({{
            cached: cachedEnvs.map(function (env) {{ return env.env_name; }}),
            rendered: rendered.map(function (env) {{ return env.env_name; }})
          }}));
        }});
        """
    )

    assert result == {"cached": ["feature/x"], "rendered": ["feature/x"]}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_share_modal_ignores_stale_loads_and_blocks_unsafe_actions():
    source = _DASHBOARD.read_text(encoding="utf-8")
    names = (
        "_setShareActions",
        "updateEnvironmentAccess",
        "_renderSharePending",
        "_renderShareError",
        "openShare",
        "renderShare",
        "_shareRequest",
        "loadShare",
        "shareCreate",
        "shareRotate",
    )
    functions = "\n".join(_js_function(source, name) for name in names)
    result = _run_node(
        f"""
        var elements = {{}};
        function element(id) {{
          if (!elements[id]) elements[id] = {{
            id: id, style: {{display: ''}}, disabled: false, value: 'stale',
            type: 'text', textContent: '', attributes: {{}},
            setAttribute: function (key, value) {{ this.attributes[key] = value; }}
          }};
          return elements[id];
        }}
        var document = {{getElementById: element}};
        var API = '/api/environments';
        var _shareBranch = '';
        var _shareRequestGeneration = 0;
        var _shareBusy = false;
        var _shareResult = null;
        var cachedEnvs = [{{branch: 'first'}}, {{branch: 'second'}}];
        function renderEnvironments() {{}}
        var pending = [];
        function fetch(url) {{
          return new Promise(function (resolve) {{ pending.push({{url: url, resolve: resolve}}); }});
        }}
        async function readResult(response) {{ return response; }}
        function showModal() {{}}
        function showToast() {{}}
        function formatDate(value) {{ return value; }}
        {functions}

        (async function () {{
          var first = openShare('first');
          var loading = {{
            status: element('share-loading').style.display,
            create: element('share-create').style.display,
            rotate: element('share-rotate').style.display,
            revoke: element('share-revoke').style.display
          }};
          var second = openShare('second');
          pending[1].resolve({{ok: true, result: {{shared: false, url: null}}}});
          await second;
          pending[0].resolve({{
            ok: true,
            result: {{shared: true, url: 'https://stale.invalid', created_at: 'old'}}
          }});
          await first;

          var beforeCreateRequests = pending.length;
          var create = shareCreate();
          var duplicate = shareCreate();
          var mutation = {{
            disabled: element('share-create').disabled,
            requestCount: pending.length - beforeCreateRequests,
            duplicateIgnored: duplicate === undefined
          }};
          pending[2].resolve({{ok: false, error: 'failed'}});
          await create;
          await shareRotate();

          console.log(JSON.stringify({{
            loading: loading,
            branch: _shareBranch,
            url: element('share-url').value,
            createDisplay: element('share-create').style.display,
            createDisabledAfterError: element('share-create').disabled,
            rotateDisplay: element('share-rotate').style.display,
            requestCountAfterInvalidRotate: pending.length,
            cardShared: cachedEnvs[1].ui_shared,
            staleCardUntouched: cachedEnvs[0].ui_shared === undefined,
            mutation: mutation
          }}));
        }})();
        """
    )

    assert result["loading"] == {
        "status": "",
        "create": "none",
        "rotate": "none",
        "revoke": "none",
    }
    assert result["branch"] == "second"
    assert result["url"] == ""
    assert result["createDisplay"] == ""
    assert result["createDisabledAfterError"] is False
    assert result["rotateDisplay"] == "none"
    assert result["requestCountAfterInvalidRotate"] == 3
    assert result["cardShared"] is False
    assert result["staleCardUntouched"] is True
    assert result["mutation"] == {
        "disabled": True,
        "requestCount": 1,
        "duplicateIgnored": True,
    }


def test_share_modal_discloses_agent_workspace_access(tmp_path):
    dashboard = _client(tmp_path).get("/")

    assert dashboard.status_code == 200
    assert "Agent Chat and Agent CLI run as this environment's own user" in (
        dashboard.text
    )
    assert "the team's Git credentials and deploy key" in dashboard.text
    assert "any agent login made in this environment" in dashboard.text
    assert "may read other team checkouts" not in dashboard.text
    assert "as is Agent CLI" not in dashboard.text


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_scoped_view_offers_agent_cli():
    """Render an environment card in scoped and operator modes and compare the
    produced HTML: the scoped card offers Agent CLI (and Agent Chat) but none
    of the operator-only items, however the template happens to spell its
    guards."""
    source = _DASHBOARD.read_text(encoding="utf-8")
    function = "".join(
        _js_function(source, name)
        for name in ("renderEnvMenu", "environmentAccessBadges", "renderEnvironments")
    )
    result = _run_node(
        f"""
        const el = {{innerHTML: '', _lastHtml: ''}};
        global.document = {{getElementById: () => el, activeElement: null}};
        global.window = {{ODU_AGENT_ENABLED: true}};
        var busyOps = {{}};
        var selectedEnvs = new Set();
        var _prevStatuses = {{}};
        function esc(value) {{ return String(value == null ? '' : value); }}
        var escAttr = esc;
        function badgeClass() {{ return ''; }}
        function containerStatsHtml() {{ return ''; }}
        function formatDate(value) {{ return esc(value); }}
        function repoHttpUrl() {{ return ''; }}
        function isGitlab() {{ return false; }}
        function extrasHtml() {{ return ''; }}
        function _fmtElapsed() {{ return ''; }}
        function _prodEnabled() {{ return false; }}
        function applyStats() {{}}
        function applyExtras() {{}}
        function updateBulkBar() {{}}
        {function}
        const env = {{
          branch: 'feature/x', env_name: 'feature/x', git_branch: 'feature/x',
          status: 'running', containers: [{{name: 'odoo', status: 'running'}}]
        }};
        var SCOPED_ENV = 'feature/x';
        renderEnvironments([env], true);
        const scoped = el.innerHTML;
        SCOPED_ENV = '';
        renderEnvironments([env], true);
        const operator = el.innerHTML;
        const items = [
          'Agent CLI', 'Agent Chat', 'Info', 'Share UI', 'Publish Odoo', 'Delete', 'Recreate'
        ];
        const has = html => Object.fromEntries(
          items.map(item => [item, html.includes('>' + item + '</button>')])
        );
        console.log(JSON.stringify({{scoped: has(scoped), operator: has(operator)}}));
        """
    )

    assert result["scoped"] == {
        "Agent CLI": True,
        "Agent Chat": True,
        # Operator-only: GET …/env-vars (Info) is not in the scoped allowlist,
        # and share management / provisioning are denied server-side.
        "Info": False,
        "Share UI": False,
        "Publish Odoo": False,
        "Delete": False,
        "Recreate": False,
    }
    assert result["operator"] == {item: True for item in result["operator"]}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_scoped_license_badge_is_a_read_only_label():
    """Run the dashboard's scoped startup block and ``loadLicense`` against a
    small DOM in both modes. A share-link visitor gets a plain label carrying
    the whole text in its title and no way into the license dialog, whose
    actions are operator-only; the operator keeps the clickable button."""
    source = _DASHBOARD.read_text(encoding="utf-8")
    # The harness starts from the element the page ships.
    assert (
        '<button id="license-badge" class="license-badge" style="display:none">'
        in source
    )
    block_start = source.index("if (SCOPED_ENV) {\n  document.body.classList.add(")
    depth = 0
    for index in range(source.index("{", block_start), len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                startup = source[block_start : index + 1]
                break
    else:
        raise AssertionError("unterminated scoped startup block")
    load_license = _js_function(source, "loadLicense")
    result = _run_node(
        f"""
        class El {{
          constructor(tag) {{
            this.tagName = tag.toUpperCase();
            this.id = ''; this.className = ''; this.title = '';
            this.textContent = ''; this.hidden = false; this.onclick = null;
            this.style = {{}}; this.dataset = {{}}; this.children = [];
            this.offsetWidth = 0;
            var el = this;
            this.classList = {{
              add: function (name) {{ el.className += ' ' + name; }},
              remove: function () {{}}
            }};
          }}
          appendChild(child) {{ this.children.push(child); }}
          replaceChildren(child) {{ this.textContent = ''; this.children = [child]; }}
          replaceWith(other) {{ attached[attached.indexOf(this)] = other; }}
          addEventListener() {{}}
          get text() {{
            return this.textContent + this.children.map(function (child) {{
              return child.text;
            }}).join('');
          }}
        }}
        var attached, SCOPED_ENV;
        var BRAND_NAME = 'Oduflow';
        var API_LICENSE = '/api/license';
        var currentLicense = null;
        var license = null;
        var window = {{matchMedia: function () {{ return {{matches: false}}; }}}};
        var document = {{
          body: {{classList: {{add: function () {{}}}}}},
          title: '',
          createElement: function (tag) {{ return new El(tag); }},
          createTextNode: function (text) {{ return {{text: text}}; }},
          getElementById: function (id) {{
            return attached.find(function (el) {{ return el.id === id; }}) || null;
          }}
        }};
        async function fetch() {{ return {{ok: true, license: license}}; }}
        async function readResult(response) {{ return response; }}
        function openLicenseModal() {{}}
        function startup() {{ {startup} }}
        {load_license}

        async function show(scopedEnv, lic) {{
          var button = new El('button');
          button.id = 'license-badge';
          button.className = 'license-badge';
          button.style.display = 'none';
          var chip = new El('span');
          chip.id = 'scoped-chip';
          attached = [chip, button];
          SCOPED_ENV = scopedEnv;
          license = lic;
          startup();
          await loadLicense();
          var first = document.getElementById('license-badge');
          var firstClass = first.className;
          // The dashboard reloads the license every minute.
          await loadLicense();
          var badge = document.getElementById('license-badge');
          return {{
            tag: badge.tagName,
            sameElement: badge === first,
            clickable: typeof badge.onclick === 'function',
            cursor: badge.style.cursor || '',
            title: badge.title,
            text: badge.text,
            display: badge.style.display,
            firstClass: firstClass,
            className: badge.className
          }};
        }}

        (async function () {{
          var licensed = {{
            type: 'business', status: 'active',
            label: 'Licensed to company: Example Holdings GmbH (internal use only)'
          }};
          var unlicensed = {{
            type: 'unlicensed', status: 'unlicensed', label: 'Unlicensed copy'
          }};
          console.log(JSON.stringify({{
            scoped: await show('feature/x', licensed),
            scopedUnlicensed: await show('feature/x', unlicensed),
            operator: await show('', licensed),
            operatorUnlicensed: await show('', unlicensed)
          }}));
        }})();
        """
    )

    label = "Licensed to company: Example Holdings GmbH (internal use only)"
    assert result["scoped"] == {
        "tag": "SPAN",
        "sameElement": True,
        "clickable": False,
        "cursor": "",
        "title": label,
        "text": label,
        "display": "",
        "firstClass": "license-badge license-business license-active license-reveal",
        "className": "license-badge license-business license-active",
    }
    assert result["scopedUnlicensed"] == {
        "tag": "SPAN",
        "sameElement": True,
        "clickable": False,
        "cursor": "",
        "title": "Unlicensed copy",
        "text": "Unlicensed copy",
        "display": "",
        # The unlicensed alert still plays on the label, once.
        "firstClass": "license-badge license-unlicensed license-alert",
        "className": "license-badge license-unlicensed",
    }
    assert result["operator"] == {
        "tag": "BUTTON",
        "sameElement": True,
        "clickable": True,
        "cursor": "pointer",
        "title": "View license details and validity period",
        "text": label,
        "display": "",
        "firstClass": "license-badge license-business license-active license-reveal",
        "className": "license-badge license-business license-active",
    }
    assert result["operatorUnlicensed"] == {
        "tag": "BUTTON",
        "sameElement": True,
        "clickable": True,
        "cursor": "pointer",
        "title": "Click to activate a license",
        "text": "Unlicensed copy",
        "display": "",
        "firstClass": "license-badge license-unlicensed license-alert",
        "className": "license-badge license-unlicensed",
    }


def test_dashboard_accepts_opencode_default_and_labels_it(tmp_path):
    dashboard = _client(tmp_path).get("/")

    assert dashboard.status_code == 200
    assert "data.default === 'opencode'" in dashboard.text
    assert "(agentType === 'opencode' ? 'OpenCode' : 'Claude')" in dashboard.text


def test_agent_chat_sits_next_to_connect_as(tmp_path):
    dashboard = _client(tmp_path).get("/").text

    connect = dashboard.index('<button class="btn btn-connect" title="Log in as a user')
    chat = dashboard.index(
        '<button class="btn btn-chat" title="Structured chat with the coding agent'
    )
    sync = dashboard.index('<button class="btn btn-sync"', connect)
    # Agent Chat sits right of Connect As, ahead of the routine actions...
    assert connect < chat < sync
    assert ">Connect As</button>" in dashboard[connect:chat]
    # ...and is no longer duplicated inside the More menu.
    assert 'role="menuitem" title="Structured chat' not in dashboard
    # Both stay plain outline actions (DESIGN.md: one primary per view).
    assert ".btn-chat:hover, .btn-chat:focus-visible {" in dashboard
    assert ".btn-main" not in dashboard


def test_minimized_window_dock_has_group_semantics_and_restores_focus(tmp_path):
    dashboard = _client(tmp_path).get("/").text
    assert 'id="min-dock" role="group"' in dashboard

    # closeMinimized must capture returnFocus BEFORE calling closer() (otherwise
    # closer() would tear down the chip and the captured element would already
    # be detached), and the focus call must happen AFTER closer() (so the
    # trigger element is still in the DOM). Asserting on the literal text does
    # not catch a reorder; pin down the order of the three statements.
    match = re.search(
        r"function closeMinimized\(id\) \{(.*?)\}\s*$",
        dashboard,
        re.DOTALL | re.MULTILINE,
    )
    assert match is not None, "closeMinimized function not found in dashboard"
    body = match.group(1)
    capture_at = body.find("returnFocus = _minimized")
    closer_at = body.find("closer()")
    focus_at = body.find("returnFocus.focus()")
    assert 0 <= capture_at < closer_at < focus_at, (
        f"closeMinimized statement order is wrong: "
        f"capture={capture_at}, closer={closer_at}, focus={focus_at}"
    )


def test_odoo_sh_import_exposes_best_effort_addon_policy(tmp_path):
    dashboard = _client(tmp_path).get("/").text

    assert 'id="import-best-effort" disabled' in dashboard
    assert "Continue if some addons are unavailable" in dashboard
    assert (
        "addon_error_policy: document.getElementById('import-best-effort').checked "
        "? 'best_effort' : 'strict'" in dashboard
    )


def test_templates_tab_exposes_pull_import_from_odoo(tmp_path):
    dashboard = _client(tmp_path).get("/").text

    assert 'onclick="openImportFromOdooModal()">Import from Odoo</button>' in dashboard
    assert 'id="import-from-odoo-modal"' in dashboard
    assert 'id="pull-import-url"' in dashboard
    assert 'id="pull-import-master-pwd"' in dashboard
    assert 'id="pull-import-db-name"' in dashboard
    assert 'id="pull-import-tpl-name"' in dashboard
    assert 'id="pull-import-without-filestore"' in dashboard
    assert "API_TEMPLATES + '/import-from-odoo'" in dashboard
    assert "HTTP URLs are allowed" in dashboard
    assert re.search(r"'import-from-odoo-modal':\s*closeImportFromOdooModal", dashboard)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_upgrade_module_picker_discards_stale_environment_responses():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "openUpgradeModules",
            "_upgradeModulesRequestIsCurrent",
            "closeUpgradeModules",
            "_disableUpgradePickerActions",
        )
    )
    harness = (
        functions
        + r"""
var API = '/api/environments';
var _upgradeModulesEnv = null;
var _upgradeModules = [];
var _upgradeSelected = new Set();
var _upgradeModulesRequest = 0;
var modalShown = false;
var pending = {};
var renders = [];
var elements = {
  'upgrade-modules-title': {textContent: ''},
  'upgrade-modules-filter': {value: '', focus: function () {}},
  'upgrade-modules-list': {innerHTML: ''},
  'upgrade-modules-count': {textContent: ''},
  'upgrade-modules-shown': {textContent: ''},
  'upgrade-modules-select-all': {disabled: false},
  'upgrade-modules-clear': {disabled: false}
};
var document = {getElementById: function (id) { return elements[id]; }};
function showModal() { modalShown = true; }
function hideModal() { modalShown = false; }
function _modalShown() { return modalShown; }
function fetch(url) {
  return new Promise(function (resolve) { pending[url] = resolve; });
}
async function readResult(value) { return value; }
function renderUpgradeModules() {
  renders.push({
    env: _upgradeModulesEnv,
    modules: _upgradeModules.map(function (item) { return item.name; })
  });
}

(async function () {
  var first = openUpgradeModules('alpha');
  closeUpgradeModules();
  var second = openUpgradeModules('beta');

  pending['/api/environments/beta/modules']({
    ok: true,
    modules: [{name: 'beta_module', version: '1'}]
  });
  await second;
  pending['/api/environments/alpha/modules']({
    ok: true,
    modules: [{name: 'alpha_module', version: '1'}]
  });
  await first;

  process.stdout.write(JSON.stringify({
    env: _upgradeModulesEnv,
    modules: _upgradeModules.map(function (item) { return item.name; }),
    renders: renders
  }));
})();
"""
    )

    result = _run_node(harness)

    assert result == {
        "env": "beta",
        "modules": ["beta_module"],
        "renders": [{"env": "beta", "modules": ["beta_module"]}],
    }


def test_upgrade_picker_offers_select_all_and_clear(tmp_path):
    dashboard = _client(tmp_path).get("/").text

    assert 'id="upgrade-modules-select-all"' in dashboard
    assert 'id="upgrade-modules-clear"' in dashboard
    assert "upgrades them with <code>odoo -u all</code>" in dashboard


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_upgrade_picker_sends_odoo_all_only_for_a_whole_selection():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "selectAllUpgradeModules",
            "clearUpgradeModules",
            "_upgradeSelectionIsEverything",
            "toggleUpgradeModule",
            "updateUpgradeCount",
            "confirmUpgradeModules",
        )
    )
    harness = (
        functions
        + r"""
var _upgradeModulesEnv = 'feature-x';
var _upgradeModules = [{name: 'base'}, {name: 'sale'}, {name: 'crm'}];
var _upgradeSelected = new Set();
var elements = {
  'upgrade-modules-count': {textContent: ''},
  'upgrade-modules-select-all': {disabled: false},
  'upgrade-modules-clear': {disabled: false}
};
var document = {getElementById: function (id) { return elements[id]; }};
var applied = [];
var toasts = [];
function renderUpgradeModules() { updateUpgradeCount(); }
function showToast(message) { toasts.push(message); }
function closeUpgradeModules() {}
async function applyModules(branch, action, modules) {
  applied.push({branch: branch, action: action, modules: modules});
}

(async function () {
  selectAllUpgradeModules();
  var whole = {
    count: elements['upgrade-modules-count'].textContent,
    selectAllDisabled: elements['upgrade-modules-select-all'].disabled,
    clearDisabled: elements['upgrade-modules-clear'].disabled
  };
  await confirmUpgradeModules();

  clearUpgradeModules();
  var cleared = {
    count: elements['upgrade-modules-count'].textContent,
    selectAllDisabled: elements['upgrade-modules-select-all'].disabled,
    clearDisabled: elements['upgrade-modules-clear'].disabled
  };

  toggleUpgradeModule({checked: true, value: 'sale'});
  await confirmUpgradeModules();

  process.stdout.write(JSON.stringify({
    whole: whole,
    cleared: cleared,
    partialCount: elements['upgrade-modules-count'].textContent,
    applied: applied,
    toasts: toasts
  }));
})();
"""
    )

    result = _run_node(harness)

    assert result == {
        "whole": {
            "count": "All 3 modules selected \u2014 runs odoo -u all",
            "selectAllDisabled": True,
            "clearDisabled": False,
        },
        "cleared": {
            "count": "No modules selected",
            "selectAllDisabled": False,
            "clearDisabled": True,
        },
        "partialCount": "1 module selected",
        # The whole list collapses to Odoo's own keyword; a partial selection
        # still travels as explicit module names.
        "applied": [
            {"branch": "feature-x", "action": "upgrade", "modules": "all"},
            {"branch": "feature-x", "action": "upgrade", "modules": "sale"},
        ],
        "toasts": [],
    }


def test_extra_addon_pickers_offer_select_all_and_clear(tmp_path):
    dashboard = _client(tmp_path).get("/").text

    assert 'id="cr-extra-select-all"' in dashboard
    assert 'id="cr-extra-clear"' in dashboard
    assert 'id="tset-extra-select-all"' in dashboard
    assert 'id="tset-extra-clear"' in dashboard
    assert "setAllExtraRepos('cr-extra', true)" in dashboard
    assert "setAllExtraRepos('tset-extra', false)" in dashboard


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_extra_repo_bulk_actions_stay_inside_their_own_picker():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "_extraRepoRows",
            "updateExtraRepoStatus",
            "setAllExtraRepos",
            "setExtraRepoActionsEnabled",
        )
    )
    harness = (
        functions
        + r"""
var EXTRA_REPO_PICKERS = {
  'cr-extra': {list: 'cr-extra-addons-checkboxes', checkbox: '.cr-extra-cb'},
  'tset-extra': {list: 'tset-extra-addons', checkbox: '.tset-extra-cb'}
};
function row(checked, hidden) {
  var cb = {checked: checked, type: 'checkbox'};
  // No branch was guessed into these rows, so the status line has only the
  // selection to report.
  var input = {value: '', hasAttribute: function () { return false; }};
  var r = {
    hidden: !!hidden, cb: cb,
    querySelector: function (sel) { return sel === '.branch-input' ? input : cb; }
  };
  cb.closest = function () { return r; };
  return r;
}
// The third create-modal repo is checked and hidden by the name filter.
var crRows = [row(false), row(false), row(true, true)];
var tsetRows = [row(true)];
var lists = {
  '.cr-extra-cb': crRows.map(function (r) { return r.cb; }),
  '.tset-extra-cb': tsetRows.map(function (r) { return r.cb; })
};
var els = {
  'cr-extra-addons-checkboxes': {querySelectorAll: function () { return crRows; }},
  'cr-extra-select-all': {disabled: true},
  'cr-extra-clear': {disabled: true},
  'cr-extra-status': {hidden: true, textContent: ''}
};
var document = {
  querySelectorAll: function (selector) { return lists[selector] || []; },
  getElementById: function (id) { return els[id]; }
};

setAllExtraRepos('cr-extra', true);
var selected = crRows.map(function (r) { return r.cb.checked; });
setExtraRepoActionsEnabled('cr-extra', true);
var enabled = {
  selectAll: els['cr-extra-select-all'].disabled,
  clear: els['cr-extra-clear'].disabled
};
// The template picker's controls are absent from this harness: a modal that is
// not on screen must not break the one that is.
setExtraRepoActionsEnabled('tset-extra', true);
setAllExtraRepos('cr-extra', false);

process.stdout.write(JSON.stringify({
  selected: selected,
  cleared: crRows.map(function (r) { return r.cb.checked; }),
  untouched: tsetRows.map(function (r) { return r.cb.checked; }),
  enabled: enabled,
  status: els['cr-extra-status'].textContent,
  statusHidden: els['cr-extra-status'].hidden
}));
"""
    )

    result = _run_node(harness)

    assert result == {
        "selected": [True, True, True],
        # Clear leaves the hidden row checked, so the status line has to say so:
        # the repo is invisible but still mounted.
        "cleared": [False, False, True],
        "untouched": [True],
        "enabled": {"selectAll": False, "clear": False},
        "status": (
            "1 selected repo is hidden by the filter and still mounted; "
            "Select all and Clear only touch visible rows."
        ),
        "statusHidden": False,
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_extra_repo_filter_and_default_branch():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    assert 'id="tset-extra-filter"' in dashboard
    assert 'id="cr-extra-default-branch"' in dashboard
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "escHtmlAttr",
            "_tsetBranchOptions",
            "extraRepoBranchChoices",
            "extraRepoBranchNames",
            "_extraRepoRows",
            "_extraReposByName",
            "updateExtraRepoStatus",
            "filterExtraRepos",
            "revealExtraRepos",
            "initExtraRepoTools",
            "applyDefaultExtraBranch",
        )
    )
    harness = (
        functions
        + r"""
// The dashboard's esc() goes through a DOM node; the attribute escaper is an
// equivalent stand-in for these plain branch names.
var esc = escHtmlAttr;
var EXTRA_REPO_PICKERS = {'tset-extra': {list: 'tset-extra-addons', checkbox: '.tset-extra-cb'}};
var cachedExtraRepos = [
  {name: 'connect-addons', repo_url: 'https://example.test/connect.git',
   branches: ['17.0'], available_branches: ['17.0', 'feature-x']},
  {name: 'odusfera-addons', repo_url: 'https://example.test/odusfera.git',
   branches: [], available_branches: ['origin/17.0', '9.0']},
  {name: 'open-up', repo_url: 'https://example.test/OpenUpgrade.git',
   branches: ['16.0'], available_branches: []}
];
function row(name, url, branch) {
  var cb = {value: name, checked: false};
  var input = {
    value: branch, attributes: {},
    hasAttribute: function (k) { return Object.hasOwn(this.attributes, k); },
    setAttribute: function (k, v) { this.attributes[k] = v; },
    removeAttribute: function (k) { delete this.attributes[k]; }
  };
  return {
    hidden: false,
    textContent: name + ' (' + url + ')',
    cb: cb,
    input: input,
    querySelector: function (sel) { return sel === '.branch-input' ? input : cb; }
  };
}
var rows = cachedExtraRepos.map(function (r) { return row(r.name, r.repo_url, ''); });
rows.push(row('legacy', 'missing', 'keep-me'));
// A repo the filter will hide, checked and therefore still mounted.
rows[0].cb.checked = true;
var els = {
  'tset-extra-addons': {querySelectorAll: function () { return rows; }},
  'tset-extra-filter': {value: 'stale'},
  'tset-extra-default-branch': {value: '', innerHTML: ''},
  'tset-extra-status': {hidden: true, textContent: ''}
};
var document = {getElementById: function (id) { return els[id]; }};

initExtraRepoTools('tset-extra');
var options = els['tset-extra-default-branch'].innerHTML;
var afterInit = {filter: els['tset-extra-filter'].value, hidden: rows.map(function (r) { return r.hidden; })};

els['tset-extra-filter'].value = 'UP';
filterExtraRepos('tset-extra');
var filtered = rows.map(function (r) { return r.hidden; });
var statusWhenSome = els['tset-extra-status'].textContent;

els['tset-extra-filter'].value = 'nothing-matches';
filterExtraRepos('tset-extra');
var statusWhenNone = els['tset-extra-status'].textContent;

// Filtered-out rows still receive the branch.
els['tset-extra-default-branch'].value = '17.0';
applyDefaultExtraBranch('tset-extra');
// One-shot: the control returns to its placeholder, so picking the same branch
// again is a fresh change event rather than a no-op.
var pickerAfterApply = els['tset-extra-default-branch'].value;
rows[0].input.value = 'hand-edited';
els['tset-extra-default-branch'].value = '17.0';
applyDefaultExtraBranch('tset-extra');

// Anything the form must act on is revealed again, filter and all.
revealExtraRepos('tset-extra');

process.stdout.write(JSON.stringify({
  options: options,
  afterInit: afterInit,
  filtered: filtered,
  statusWhenSome: statusWhenSome,
  statusWhenNone: statusWhenNone,
  pickerAfterApply: pickerAfterApply,
  revealed: rows.map(function (r) { return r.hidden; }),
  statusAfterReveal: {text: els['tset-extra-status'].textContent, hidden: els['tset-extra-status'].hidden},
  branches: rows.map(function (r) { return r.input.value; }),
  checked: rows.map(function (r) { return r.cb.checked; })
}));
"""
    )

    result = _run_node(harness)

    hidden_selection = (
        "1 selected repo is hidden by the filter and still mounted; "
        "Select all and Clear only touch visible rows."
    )
    assert result == {
        "options": (
            '<option value="">Set branch\u2026</option>'
            '<option value="9.0">9.0 (1 repo)</option>'
            '<option value="16.0">16.0 (1 repo)</option>'
            '<option value="17.0">17.0 (2 repos)</option>'
            '<option value="feature-x">feature-x (1 repo)</option>'
        ),
        "afterInit": {"filter": "", "hidden": [False, False, False, False]},
        "filtered": [True, True, False, True],
        "statusWhenSome": hidden_selection,
        "statusWhenNone": "No repos match the filter. " + hidden_selection,
        "pickerAfterApply": "",
        "revealed": [False, False, False, False],
        "statusAfterReveal": {"text": "", "hidden": True},
        # Only repos that have the branch get it; nothing gets ticked. The
        # second apply restores the branch edited away by hand.
        "branches": ["17.0", "17.0", "", "keep-me"],
        "checked": [True, False, False, False],
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_create_modal_branch_suggestions_match_the_branch_picker():
    """Both suggestion lists offer mountable names, not raw remote refs."""
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "escAttr",
            "escHtmlAttr",
            "_tsetBranchOptions",
            "extraRepoBranchChoices",
            "extraRepoBranchNames",
            "extraRepoBranchDatalist",
        )
    )
    harness = (
        functions
        + r"""
// A repo cloned before on-demand registration lists refs/remotes/, so its
// downloaded branches read "origin/17.0" and include origin/HEAD.
var legacy = {name: 'legacy', branches: ['origin/17.0', 'origin/HEAD', '17.0'],
              available_branches: ['18.0']};
process.stdout.write(JSON.stringify({
  datalist: extraRepoBranchDatalist(legacy),
  picker: extraRepoBranchNames(legacy)
}));
"""
    )

    result = _run_node(harness)

    assert result == {
        "datalist": (
            '<datalist id="extra-branches-legacy">'
            '<option value="17.0"></option>'
            '<option value="18.0"></option>'
            "</datalist>"
        ),
        "picker": ["17.0", "18.0"],
    }


def test_branch_required_error_reveals_filtered_extra_repos():
    """An error naming repos must not leave any of them behind the filter."""
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    errors = [
        m.start()
        for m in re.finditer(r"Branch is required for extra addon\(s\)", dashboard)
    ]
    assert len(errors) == 2  # create modal + template settings
    for start in errors:
        assert "revealExtraRepos(" in dashboard[start - 300 : start]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_template_settings_form_round_trips_attribute_and_prototype_key_values():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "escHtmlAttr",
            "parseEnvLines",
            "_tsetNormalizeExtras",
            "_tsetCollectForm",
        )
    )
    harness = (
        functions
        + r"""
var fields = {
  'template-settings-error': {style: {}},
  'tset-image': {value: 'odoo:19.0'},
  'tset-repo': {value: 'https://example.test/addons.git'},
  'tset-git-user': {value: "O'Reilly"},
  'tset-auto-install': {value: ''},
  'tset-env-vars': {value: '__proto__=polluted\nWORKERS=2', readOnly: false},
  'tset-local-path': {value: ''},
  'tset-overlay': {value: 'auto'}
};
function checkbox(value, branch) {
  return {
    value: value,
    closest: function (selector) {
      if (selector !== '.check-item') throw new Error('Unexpected row selector');
      return {
        querySelector: function (inputSelector) {
          if (inputSelector !== '.tset-extra-branch') {
            throw new Error('Unexpected input selector');
          }
          return {value: branch};
        }
      };
    }
  };
}
global.document = {
  querySelectorAll: function () {
    return [
      checkbox('__proto__', "feature'quote"),
      checkbox('missing"repo\\name', 'release\\candidate')
    ];
  },
  querySelector: function () {
    throw new Error('Repository names must not be interpolated into selectors');
  },
  getElementById: function (id) { return fields[id]; }
};
var _templateSettingsMeta = JSON.parse(
  '{"__proto__":{"keep":true},"custom":{"preserved":true}}'
);
var normalized = _tsetNormalizeExtras(JSON.parse(
  '{"__proto__":"main","constructor":"stable"}'
));
var collected = _tsetCollectForm();
process.stdout.write(JSON.stringify({
  escaped: escHtmlAttr("feature'quote&\"<>"),
  normalized: normalized,
  collected: collected
}));
"""
    )

    assert _run_node(harness) == {
        "escaped": "feature'quote&amp;&quot;&lt;&gt;",
        "normalized": {"__proto__": "main", "constructor": "stable"},
        "collected": {
            "__proto__": {"keep": True},
            "custom": {"preserved": True},
            "odoo_image": "odoo:19.0",
            "repo_url": "https://example.test/addons.git",
            "git_user": "O'Reilly",
            "auto_install_modules": "",
            "env_vars": {"__proto__": "polluted", "WORKERS": "2"},
            "extra_addons": {
                "__proto__": "feature'quote",
                'missing"repo\\name': "release\\candidate",
            },
            "use_overlay": None,
        },
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_create_template_env_vars_refresh_and_preserve_multiline_inheritance():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in ("parseEnvLines", "formatEnvLines", "fillCreateTemplateEnvVars")
    )
    harness = (
        functions
        + r"""
var CREATE_ENV_HINT = 'Environment variables';
var fields = {
  'cr-env-vars': {value: ''},
  'cr-env-vars-hint': {textContent: ''}
};
global.document = {
  getElementById: function (id) { return fields[id]; }
};
fillCreateTemplateEnvVars({env_vars: {TOKEN: 'customer-a', WORKERS: '2'}});
var first = fields['cr-env-vars'].value;
fields['cr-env-vars'].value = 'TOKEN=manual-edit';
fillCreateTemplateEnvVars({env_vars: {TOKEN: 'customer-b', LIMIT: '600'}});
var switched = fields['cr-env-vars'].value;
fillCreateTemplateEnvVars({env_vars: {
  CERT: '-----BEGIN-----\nbase64=payload\n-----END-----',
  WORKERS: '4'
}});
process.stdout.write(JSON.stringify({
  first: first,
  switched: switched,
  multilineField: fields['cr-env-vars'].value,
  multilineParsed: parseEnvLines(fields['cr-env-vars'].value),
  multilineHint: fields['cr-env-vars-hint'].textContent
}));
"""
    )

    assert _run_node(harness) == {
        "first": "TOKEN=customer-a\nWORKERS=2",
        "switched": "TOKEN=customer-b\nLIMIT=600",
        "multilineField": "WORKERS=4",
        "multilineParsed": {"WORKERS": "4"},
        "multilineHint": (
            "Environment variables 1 multiline template value is inherited "
            "unchanged and omitted here."
        ),
    }


def test_chat_markdown_is_sanitized_with_vendored_dompurify(tmp_path):
    """Regression for the bypassable hand-rolled sanitizer (entity-encoded
    scheme whitespace like ``java&Tab;script:``, SVG ``xlink:href``): marked's
    raw-HTML output must go through the vendored DOMPurify with the markdown
    allow-list, keep a plain-text fallback when DOMPurify is unavailable, and the
    dashboard must load purify.min.js before chat.js. (Static wiring checks:
    the repo has no DOM test harness — jsdom is not available — so a
    behavioral render test cannot run here.)"""
    chat = (_DASHBOARD.parent / "static" / "chat.js").read_text(encoding="utf-8")

    # marked output is sanitized by DOMPurify, markdown allow-list only (no
    # SVG/MathML — kills xlink:href), with style/form forbidden.
    assert "window.DOMPurify.sanitize(html," in chat
    assert "USE_PROFILES" not in chat
    tags = chat.split("ALLOWED_TAGS: [", 1)[1].split("]", 1)[0]
    attrs = chat.split("ALLOWED_ATTR: [", 1)[1].split("]", 1)[0]
    for tag in ("svg", "form", "input", "style", "label", "video", "img"):
        assert f"'{tag}'" not in tags
    for attr in ("id", "name", "for", "class", "style", "src"):
        assert f"'{attr}'" not in attrs
    # Missing-DOMPurify (or marked failure) fallback: plain escaped text, never
    # unsanitized HTML.
    assert "if (html == null || !window.DOMPurify)" in chat
    assert "d.textContent = text;" in chat
    # Every kept anchor is forced external-safe.
    assert "afterSanitizeAttributes" in chat
    assert "node.setAttribute('rel', 'noopener noreferrer');" in chat

    client = _client(tmp_path)
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    # purify.min.js loads before chat.js (renderMarkdown needs it at parse
    # time), and the vendored asset is actually served with its license intact.
    purify_at = dashboard.text.index("loadScript('/static/purify.min.js')")
    chat_at = dashboard.text.index("/static/chat.js?v=")
    assert purify_at < chat_at
    purify = client.get("/static/purify.min.js")
    assert purify.status_code == 200
    assert b"DOMPurify" in purify.content
    assert b"@license DOMPurify" in purify.content


def test_prompt_dialog_escape_is_handled_on_the_overlay(tmp_path):
    """The typed-confirmation prompt (Delete/Restore Production) has no id, so
    the global MODAL_CLOSERS Escape handler cannot close it. Escape must be
    handled on the overlay itself — the input-only listener stopped working as
    soon as focus moved to the Cancel/confirm buttons."""
    dashboard = _client(tmp_path).get("/")

    assert dashboard.status_code == 200
    assert re.search(
        r"overlay\.addEventListener\('keydown',\s*function\(e\)\s*\{\s*"
        r"if \(e\.key === 'Escape'\) \{ e\.stopPropagation\(\); close\(null\); \}",
        dashboard.text,
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_secret_editor_masks_values_and_keeps_update_and_replace_independent():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "clearSecretKeyResult",
            "canUpdateSecretKey",
            "secretKeyPath",
            "secretValueField",
            "updateSecretValueMode",
            "validateSecretKey",
            "validateSecretValue",
            "openSecretModal",
            "closeSecretModal",
            "submitSecret",
        )
    )
    harness = (
        functions
        + r"""
const assert = require('node:assert/strict');
var API_SECRETS = '/api/secrets';
var secretTypes = {config: 'json', plain: 'text'};
var secretEditingName = '';
var secretSaving = '';
var fields = {};
var resultWrites = [];
var document = {getElementById: function(id) {
  if (id === 'secret-key-result' && !fields[id]) {
    var state = {hidden: true, text: ''};
    fields[id] = {
      get hidden() { return state.hidden; },
      set hidden(v) { state.hidden = v; resultWrites.push('hidden=' + v); },
      get textContent() { return state.text; },
      set textContent(v) { state.text = v; resultWrites.push('text=' + (v ? 'set' : 'cleared')); }
    };
  }
  if (!fields[id]) fields[id] = {
    id: id, value: '', checked: false, disabled: false, hidden: false, textContent: '',
    style: {}, setAttribute: function(k, v) { this[k] = v; }, focus: function() {}
  };
  return fields[id];
}};
function field(id) { return document.getElementById('secret-' + id); }
var visible = false;
function showModal() { visible = true; }
function hideModal() { visible = false; }
function showToast() {}
async function loadSecrets() {}
async function readResult(r) { return r; }
var requests = [];
var reply = {ok: true, result: {created: false, updated: true}};
async function fetch(url, options) {
  requests.push({url: url, body: JSON.parse(options.body)});
  return reply;
}
(async function() {
  openSecretModal('config');
  assert.equal(field('name').value, 'config');
  assert.equal(field('name').readOnly, true);
  assert.equal(field('hide-value').checked, true);
  assert.equal(field('hide-value').disabled, false);
  assert.equal(field('key-value').type, 'password');
  assert.equal(field('json-fields').hidden, false);
  assert.equal(field('submit').hidden, true);
  field('key').value = '/database/password';
  field('key-value').value = 'true';
  field('json-value').value = '{invalid replacement';
  validateSecretValue();
  assert.equal(field('update-submit').disabled, false);
  assert.equal(field('replace-submit').disabled, true);
  await submitSecret('update');
  assert.deepEqual(requests.pop(), {
    url: '/api/secrets/config/update-json',
    body: {path: '/database/password', value: 'true'}
  });
  assert.equal(visible, true);
  assert.equal(field('key-value').value, '');
  assert.equal(field('key').value, '/database/password');
  assert.equal(field('json-value').value, '{invalid replacement');
  assert.equal(field('key-result').hidden, false);
  assert.ok(field('key-result').textContent.startsWith('Key updated: /database/password.'));
  // aria-live regions only announce mutations while rendered: unhide, then write.
  assert.deepEqual(resultWrites.slice(-2), ['hidden=false', 'text=set']);
  assert.equal(field('update-submit').disabled, true);

  field('key').value = '  environment.OPENROUTER_API_KEY  ';
  field('key-value').value = 'new-private';
  validateSecretKey();
  assert.equal(field('update-submit').disabled, false);
  reply = {ok: true, result: {created: true, updated: false}};
  await submitSecret('update');
  assert.deepEqual(requests.pop(), {
    url: '/api/secrets/config/update-json',
    body: {path: 'environment.OPENROUTER_API_KEY', value: 'new-private'}
  });
  assert.equal(visible, true);
  assert.ok(field('key-result').textContent.startsWith('Key created: environment.OPENROUTER_API_KEY.'));
  assert.equal(field('key').value, 'environment.OPENROUTER_API_KEY');
  assert.ok(!field('key-result').textContent.includes('new-private'));
  assert.equal(field('key-value').value, '');
  clearSecretKeyResult();
  assert.equal(field('key-result').hidden, true);
  assert.equal(field('key-result').textContent, '');
  closeSecretModal();
  ['value', 'multiline-value', 'key', 'key-value', 'json-value'].forEach(id => assert.equal(field(id).value, ''));

  openSecretModal('config');
  field('key').value = '   ';
  field('key-value').value = 'must-not-submit';
  assert.equal(validateSecretKey(), false);
  field('key').value = 'invalid..path';
  field('key-value').value = 'must-not-submit';
  field('json-value').value = '{"number":123}';
  validateSecretValue();
  assert.equal(field('update-submit').disabled, true);
  assert.equal(field('replace-submit').disabled, false);
  await submitSecret();
  assert.deepEqual(requests.pop(), {
    url: '/api/secrets/config/set', body: {value: '{"number":123}', value_type: 'json'}
  });

  openSecretModal('plain');
  field('value').value = 'masked-draft';
  field('value-type').value = 'json';
  updateSecretValueMode();
  assert.equal(field('json-value').value, '');
  assert.equal(field('key').disabled, true);
  assert.equal(field('update-submit').disabled, true);
  field('hide-value').checked = false;
  updateSecretValueMode();
  assert.equal(field('key-value').type, 'text');
  assert.equal(field('json-fields').hidden, false);
  field('value-type').value = 'text';
  updateSecretValueMode();
  assert.equal(field('value').value, 'masked-draft');
  assert.equal(field('value').type, 'text');
  assert.equal(field('submit').hidden, false);
  await submitSecret();
  assert.deepEqual(requests.pop(), {
    url: '/api/secrets/plain/set', body: {value: 'masked-draft', value_type: 'text'}
  });

  var multiline = '\n  test-only\n\nsecond line  \n';
  for (const name of ['', 'plain']) {
    openSecretModal(name);
    field('name').value = name || 'new-secret';
    field('value-type').value = 'multiline';
    updateSecretValueMode();
    assert.equal(field('multiline-value').value, '');
    assert.equal(field('multiline-value')['data-masked'], 'true');
    assert.equal(field('multiline-value').hidden, false);
    assert.equal(field('value').hidden, true);
    assert.equal(field('value-label').htmlFor, 'secret-multiline-value');
    field('multiline-value').value = multiline;
    field('hide-value').checked = false;
    updateSecretValueMode();
    assert.equal(field('multiline-value')['data-masked'], 'false');
    field('hide-value').checked = true;
    field('value-type').value = 'json';
    updateSecretValueMode();
    assert.equal(field('json-value').value, '');
    field('value-type').value = 'multiline';
    updateSecretValueMode();
    await submitSecret();
    assert.deepEqual(requests.pop(), {
      url: '/api/secrets/' + (name || 'new-secret') + '/set',
      body: {value: multiline, value_type: 'text'}
    });
    assert.equal(field('multiline-value').value, '');
  }

  openSecretModal();
  field('name').value = 'new-secret';
  field('value-type').value = 'json';
  updateSecretValueMode();
  assert.equal(field('update-submit').disabled, true);
  assert.equal(field('replace-submit').textContent, 'Save JSON');
  closeSecretModal();

  openSecretModal('config');
  field('key').value = '/database/password';
  field('key-value').value = 'retry-me';
  reply = {ok: false, error: 'Rejected'};
  await submitSecret('update');
  assert.equal(visible, true);
  assert.equal(field('key-value').value, 'retry-me');
  assert.equal(field('error').textContent, 'Rejected');
  assert.equal(field('update-submit').disabled, false);
  assert.equal(secretSaving, '');
  requests = [];
  var finish;
  fetch = function(url, options) {
    requests.push({url: url, body: JSON.parse(options.body)});
    return new Promise(resolve => { finish = resolve; });
  };
  var pending = submitSecret('update');
  assert.equal(field('update-submit').textContent, 'Saving…');
  assert.equal(field('replace-submit').disabled, true);
  assert.equal(field('value-type').disabled, true);
  await submitSecret('update');
  closeSecretModal();
  assert.equal(visible, true);
  assert.equal(requests.length, 1);
  finish({ok: true, result: {created: false, updated: true}});
  await pending;
  assert.equal(visible, true);
  assert.ok(field('key-result').textContent.startsWith('Key updated:'));
  closeSecretModal();
  assert.equal(visible, false);
  assert.equal(field('key-result').hidden, true);
  process.stdout.write(JSON.stringify({ok: true}));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )
    assert _run_node(harness) == {"ok": True}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_long_extra_repo_list_folds_and_filters_without_losing_state():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "extrasHtml",
            "_extrasQuery",
            "applyExtrasState",
            "measureExtras",
            "pruneExtrasState",
            "extrasFilterInput",
            "extrasFilterKey",
            "toggleExtras",
        )
    )
    harness = (
        functions
        + r"""
var _extrasOpen = Object.create(null);
var _extrasFilter = Object.create(null);
function getComputedStyle() { return {lineHeight: '20px'}; }
// Stand-in for the dashboard's DOM-based esc(): enough to inspect the markup.
function esc(s) {
  return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
}
function classes() {
  var set = new Set();
  return {
    toggle: function (name, on) { if (on) set.add(name); else set.delete(name); },
    add: function (name) { set.add(name); },
    contains: function (name) { return set.has(name); }
  };
}
function makeBox(branch, repos, fullHeight) {
  var attrs = {'data-extras-for': branch};
  var items = repos.map(function (repo) {
    var attrs = {'data-search': (repo[0] + ' (' + repo[1] + ')').toLowerCase()};
    return {hidden: false, getAttribute: function (key) { return attrs[key]; }};
  });
  var nodes = {
    '.extras-filter': {value: ''},
    '.extras-toggle': {
      hidden: false, textContent: '', attrs: {},
      setAttribute: function (k, v) { this.attrs[k] = v; }
    },
    '.extras-match': {textContent: '', classList: classes()},
    '.extras-list': {hidden: false},
    // The wrapper is never clamped, so it is what carries the full height.
    '.extras-items': {
      scrollHeight: fullHeight,
      getClientRects: function () { return [1]; }
    }
  };
  var box = {
    classList: classes(),
    getAttribute: function (k) { return attrs[k]; },
    querySelector: function (sel) { return nodes[sel]; },
    querySelectorAll: function () { return items; }
  };
  nodes['.extras-filter'].closest = function () { return box; };
  nodes['.extras-toggle'].closest = function () { return box; };
  box.nodes = nodes;
  box.items = items;
  return box;
}
function snapshot(box) {
  return {
    overflow: box.classList.contains('has-overflow'),
    clamped: box.classList.contains('is-clamped'),
    visible: box.items.filter(function (i) { return !i.hidden; }).length,
    listHidden: box.nodes['.extras-list'].hidden,
    match: box.nodes['.extras-match'].textContent,
    toggleHidden: box.nodes['.extras-toggle'].hidden,
    toggle: box.nodes['.extras-toggle'].textContent,
    expanded: box.nodes['.extras-toggle'].attrs['aria-expanded']
  };
}

var out = {};
// The rendered item is "name (branch)" and both halves are searchable.
var markup = extrasHtml('work', {'web-OCA': '16.0'}, 3);
out.markup = {
  search: /data-search="([^"]*)"/.exec(markup)[1],
  wrapped: markup.indexOf('<div class="extras-items">') !== -1
};

var short = makeBox('short', [['web-OCA', '16.0'], ['queue-OCA', '16.0']], 40);
applyExtrasState(short);
out.short = snapshot(short);

var repos = [
  ['account-payment-OCA', '17.0'],
  ['account-invoicing-OCA', '17.0'],
  ['web-OCA', '16.0'],
  ['queue-OCA', '16.0']
];
var long = makeBox('work', repos, 200);
applyExtrasState(long);
out.folded = snapshot(long);

toggleExtras(long.nodes['.extras-toggle']);
out.unfolded = snapshot(long);
toggleExtras(long.nodes['.extras-toggle']);

var input = long.nodes['.extras-filter'];
input.value = 'Account';
extrasFilterInput(input);
out.filtered = snapshot(long);

input.value = '16.0';
extrasFilterInput(input);
out.byBranch = snapshot(long);

input.value = 'stock';
extrasFilterInput(input);
out.missing = snapshot(long);

// A re-render builds a fresh box: the stored filter is applied back to it.
var rerendered = makeBox('work', repos, 200);
applyExtrasState(rerendered);
out.rerenderValue = rerendered.nodes['.extras-filter'].value;

var stopped = false;
extrasFilterKey({
  key: 'Escape',
  preventDefault: function () {},
  stopPropagation: function () { stopped = true; }
}, input);
out.escape = {stopped: stopped, value: input.value, state: snapshot(long)};

// A deleted environment leaves no state behind: recreating it under the same
// name must not inherit the old fold/filter.
_extrasFilter['gone'] = 'web';
_extrasOpen['gone'] = true;
pruneExtrasState(['work', 'short']);
out.pruned = {
  filter: 'gone' in _extrasFilter,
  open: 'gone' in _extrasOpen,
  kept: 'work' in _extrasFilter
};

process.stdout.write(JSON.stringify(out));
"""
    )

    result = _run_node(harness)

    assert result["markup"]["search"] == "web-oca (16.0)"
    assert result["markup"]["wrapped"] is True
    assert result["short"]["overflow"] is False
    assert result["short"]["visible"] == 2
    assert result["folded"] == {
        "overflow": True,
        "clamped": True,
        "visible": 4,
        "listHidden": False,
        "match": "",
        "toggleHidden": False,
        "toggle": "Show all (4)",
        "expanded": "false",
    }
    assert result["unfolded"]["clamped"] is False
    assert result["unfolded"]["toggle"] == "Collapse"
    assert result["unfolded"]["expanded"] == "true"
    # Matches are shown in full even though the list is folded.
    assert result["filtered"]["visible"] == 2
    assert result["filtered"]["clamped"] is False
    assert result["filtered"]["match"] == "2 of 4"
    assert result["filtered"]["toggleHidden"] is True
    # A branch is as good a filter as a repo name.
    assert result["byBranch"]["visible"] == 2
    assert result["byBranch"]["match"] == "2 of 4"
    assert result["missing"]["visible"] == 0
    assert result["missing"]["listHidden"] is True
    assert result["missing"]["overflow"] is True
    assert "not included" in result["missing"]["match"]
    assert result["rerenderValue"] == "stock"
    assert result["escape"]["stopped"] is True
    assert result["escape"]["value"] == ""
    assert result["escape"]["state"]["visible"] == 4
    assert result["escape"]["state"]["clamped"] is True
    assert result["pruned"] == {"filter": False, "open": False, "kept": True}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_production_env_vars_forms():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "parseEnvLines",
            "formatEnvLines",
            "_parseProductionEnvLines",
            "_parseKvLines",
            "prodApplySettings",
            "submitCreateProduction",
            "isAmbiguousGatewayStatus",
            "_fmtElapsed",
            "_prodSettingsHtml",
            "_prodServerModeSelect",
            "esc",
            "escAttr",
            "escHtmlAttr",
        )
    )
    result = _run_node(
        functions
        + r"""
var fields = {};
global.document = {
  getElementById: id => fields[id],
  createElement: () => ({textContent: '', get innerHTML() {
    return this.textContent.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }})
};
global.window = {_teamBaseDomain: 'example.com'};
var _prodSettingsDirty = {}, API_PRODUCTIONS = '/api/productions';
var sent = [], errors = [];
function showToast(msg, error) { if (error) errors.push(msg); }
async function confirmDialog() { return true; }
async function _prodPost(url, body) { sent.push(body); return null; }
// Creation posts with its own fetch so the dialog can show progress.
async function fetch(url, options) { sent.push(JSON.parse(options.body)); return {ok: false, status: 400}; }
async function readResult() { return {ok: false, error: 'refused'}; }
async function loadProductions() {}
global.document.body = {contains: () => true};
['cp-name', 'cp-repo', 'cp-branch', 'cp-domain', 'cp-xdomains', 'cp-image',
 'cp-template', 'cp-fromenv', 'cp-auto', 'cp-mode', 'cp-set-envvars', 'cp-envvars',
 'cp-error', 'cp-submit', 'cp-cancel', 'cp-progress', 'cp-elapsed',
 'ps-domain-erp', 'ps-xdomains-erp', 'ps-image-erp', 'ps-repo-erp',
 'ps-branch-erp', 'ps-gituser-erp', 'ps-extras-erp', 'ps-envvars-erp'].forEach(
 id => fields[id] = {value: '', defaultValue: '', checked: false, disabled: false,
                    style: {}, scrollIntoView() {}});
fields['create-prod-modal'] = {querySelector: s => fields[s.slice(1)]};
fields['cp-name'].value = 'erp';
fields['cp-fromenv'].value = 'dev';
(async () => {
  await submitCreateProduction();
  fields['cp-set-envvars'].checked = true;
  await submitCreateProduction();
  fields['cp-envvars'].value = 'TOKEN=secret:api\nOPTIONS=a,b,X=c';
  await submitCreateProduction();
  fields['cp-envvars'].value = 'BROKEN';
  await submitCreateProduction();
  fields['cp-envvars'].value = 'KEY = value';
  await submitCreateProduction();
  fields['cp-envvars'].value = 'KEY= value';
  await submitCreateProduction();
  fields['cp-envvars'].value = 'OPTIONS=a b,c';
  await submitCreateProduction();
  var env = fields['ps-envvars-erp'];
  env.value = env.defaultValue = 'TOKEN=secret:api';
  await prodApplySettings('erp');
  env.value = '';
  await prodApplySettings('erp');
  env.value = 'TOKEN=secret:replacement';
  await prodApplySettings('erp');
  env.disabled = true;
  await prodApplySettings('erp');
  var rendered = _prodSettingsHtml({name: 'erp', env_vars: {
    TOKEN: 'secret:api', HTML: '</textarea><script>bad</script>'
  }});
  var multiline = _prodSettingsHtml({name: 'erp', env_vars: {CERT: 'a\nb'}});
  process.stdout.write(JSON.stringify({
    variables: sent.map(body => Object.hasOwn(body, 'env_vars') ? body.env_vars : null),
    errors: errors,
    referenceShown: rendered.includes('TOKEN=secret:api'),
    monoClass: rendered.includes('<textarea class="mono-input" id="ps-envvars-erp"'),
    escaped: rendered.includes('&lt;/textarea&gt;&lt;script&gt;bad&lt;/script&gt;'),
    multilineDisabled: /id="ps-envvars-erp"[^>]*disabled/.test(multiline)
  }));
})();
"""
    )
    assert result == {
        # A refused line sends nothing at all, so only the accepted submissions
        # (and the four Settings applies) appear here.
        "variables": [
            None,
            {},
            {"TOKEN": "secret:api", "OPTIONS": "a,b,X=c"},
            {"OPTIONS": "a b,c"},
            None,
            {},
            {"TOKEN": "secret:replacement"},
            None,
        ],
        # Spaces around the "=" are refused instead of ending up inside the
        # value, which would disable the textarea for good.
        "errors": [
            "Environment variables: each line must be KEY=VALUE, with no "
            'space around the "="'
        ]
        * 3,
        "referenceShown": True,
        "monoClass": True,
        "escaped": True,
        "multilineDisabled": True,
    }
    # .form-group textarea would otherwise override the class on font-family.
    assert (
        ".form-group textarea.mono-input { font-family: var(--font-mono);" in dashboard
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
@pytest.mark.parametrize("operation", ["switch", "update"])
def test_partial_environment_failure_opens_result_modal(operation):
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    names = [
        "showSyncResult",
        "readResult",
        "confirmSwitchBranch" if operation == "switch" else "confirmUpdateEnv",
    ]
    functions = "\n".join(_js_function(dashboard, name) for name in names)
    harness = (
        functions
        + r"""
var elements = {};
var document = {getElementById: id => elements[id] || (elements[id] = {value: '', textContent: '', innerHTML: ''})};
var _switchBranchEnv = 'old', _updateEnv = 'old', _updateEnvInitial = '', _updateEnvHostnameInitial = '', _updateEnvSeq = 0;
var API = '/api/environments', modals = [], toasts = [];
function hideModal() {}
function showModal(id) { modals.push(id); }
function showToast(text) { toasts.push(text); }
function setBusy() {}
function clearBusy() {}
function esc(text) { return String(text).replace(/</g, '&lt;'); }
async function loadEnvironments() {}
document.getElementById('switch-branch-input').value = 'feature/new';
document.getElementById('update-env-newname').value = 'renamed';
var payload = {ok: false, error: 'failed', result: {
    env_name: 'renamed', renamed_from: 'old', action: 'upgrade', exit_code: 1,
    message: "Renamed old to renamed. Dependency/module action failed.",
    output: 'Traceback: missing <dependency>'
}};
async function fetch() { return {ok: false, status: 500, text: async () => JSON.stringify(payload)}; }
"""
    )
    if operation == "switch":
        # The switch route reports a completed switch with a failed apply as
        # a completed request: 200 with ok:true and the result's exit_code,
        # unlike /update which keeps 500/ok:false.
        harness += (
            "\npayload = {ok: true, result: payload.result};\n"
            "fetch = async () => ({ok: true, status: 200,"
            " text: async () => JSON.stringify(payload)});\n"
        )
    harness += f"\n(async () => {{ await {'confirmSwitchBranch' if operation == 'switch' else 'confirmUpdateEnv'}(); process.stdout.write(JSON.stringify({{modals, toasts, title: elements['sync-result-title'].textContent, html: elements['sync-result-body'].innerHTML}})); }})();"
    result = _run_node(harness)
    assert result["modals"] == ["sync-result-modal"]
    assert result["toasts"] == []
    assert "renamed" in result["title"]
    assert "Failed" in result["html"]
    assert "Exit code: 1" in result["html"]
    assert "Traceback: missing &lt;dependency>" in result["html"]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_create_production_shows_progress_and_reports_in_the_dialog():
    """Creation pulls an image and initializes a database for minutes: the
    dialog must show that it is working, refuse a second submit, and keep the
    outcome where the operator is looking."""
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in (
            "submitCreateProduction",
            "isAmbiguousGatewayStatus",
            "_fmtElapsed",
            "parseEnvLines",
            "_parseProductionEnvLines",
        )
    )
    result = _run_node(
        functions
        + r"""
var fields = {}, attached = true, toasts = [], reloads = 0, pending = [];
['cp-name', 'cp-repo', 'cp-branch', 'cp-domain', 'cp-xdomains', 'cp-image',
 'cp-template', 'cp-fromenv', 'cp-auto', 'cp-mode', 'cp-set-envvars', 'cp-envvars',
 'cp-error', 'cp-submit', 'cp-cancel', 'cp-progress', 'cp-elapsed'].forEach(
 id => fields[id] = {value: '', checked: false, disabled: false, textContent: '',
                     style: {}, scrollIntoView() {}});
fields['create-prod-modal'] = {querySelector: s => fields[s.slice(1)], remove() { attached = false; }};
global.document = {
  getElementById: id => (id === 'create-prod-modal' && !attached) ? null : fields[id],
  body: {contains: () => attached}
};
global.window = {_teamBaseDomain: ''};
var API_PRODUCTIONS = '/api/productions';
function showToast(msg, error) { toasts.push({msg: msg, error: !!error}); }
async function loadProductions() { reloads += 1; }
function fetch() { return new Promise(resolve => pending.push(resolve)); }
async function readResult(r) { return r.body; }
function state() {
  return {
    disabled: fields['cp-submit'].disabled,
    label: fields['cp-submit'].textContent,
    cancel: fields['cp-cancel'].textContent,
    progress: fields['cp-progress'].style.display || '',
    error: fields['cp-error'].style.display === 'block' ? fields['cp-error'].textContent : ''
  };
}
(async () => {
  var out = {};
  fields['cp-name'].value = 'erp';
  await submitCreateProduction();
  out.missingDomain = state();
  out.requestsAfterInvalid = pending.length;

  fields['cp-domain'].value = 'erp.example.com';
  fields['cp-repo'].value = 'git@github.com:acme/erp.git';
  fields['cp-branch'].value = 'production';
  fields['cp-image'].value = 'odoo:19.0';
  var running = submitCreateProduction();
  out.running = state();
  pending.shift()({ok: false, status: 409, body: {ok: false, error: 'Production busy'}});
  await running;
  out.failed = state();

  running = submitCreateProduction();
  pending.shift()({ok: true, status: 200, body: {ok: true, notes: ['OduMCP setup failed.']}});
  await running;
  out.created = {attached: attached, reloads: reloads, toast: toasts[toasts.length - 1]};

  attached = true;
  running = submitCreateProduction();
  attached = false;  // closed while the request ran
  pending.shift()({ok: false, status: 400, body: {ok: false, error: 'Domain taken'}});
  await running;
  out.closedThenFailed = toasts[toasts.length - 1];

  // Closed mid-flight, then reopened for another production: the first
  // request's success must not remove the new dialog.
  attached = true;
  var first = fields['create-prod-modal'];
  running = submitCreateProduction();
  var reopened = {removed: false, remove() { this.removed = true; }};
  fields['create-prod-modal'] = reopened;
  pending.shift()({ok: true, status: 200, body: {ok: true, notes: []}});
  await running;
  out.reopenedKept = !reopened.removed && !attached;
  process.stdout.write(JSON.stringify(out));
})();
"""
    )

    assert result == {
        "missingDomain": {
            "disabled": False,
            "label": "",
            "cancel": "",
            "progress": "",
            "error": "Name and domain are required.",
        },
        "requestsAfterInvalid": 0,
        "running": {
            "disabled": True,
            "label": "Creating…",
            "cancel": "Close",
            "progress": "block",
            "error": "",
        },
        "failed": {
            "disabled": False,
            "label": "Create production",
            "cancel": "Cancel",
            "progress": "none",
            "error": "Production busy",
        },
        "created": {
            "attached": False,
            "reloads": 1,
            # A creation note (a failed OduMCP setup) persists like an error.
            "toast": {
                "msg": 'Production "erp" created. OduMCP setup failed.',
                "error": True,
            },
        },
        "closedThenFailed": {"msg": "Domain taken", "error": True},
        "reopenedKept": True,
    }


def test_create_production_explains_ssh_urls_and_mcp_failures(tmp_path):
    dashboard = _client(tmp_path).get("/").text

    assert (
        "HTTPS or SSH (<code>git@github.com:owner/repo.git</code>). For a private "
        "repository, use the SSH URL with the team deploy key" in dashboard
    )
    assert 'id="cp-progress" role="status" aria-live="polite"' in dashboard
    # Status is never color alone: the badge names the failure.
    assert "p.mcp_status === 'sync_failed'" in dashboard
    assert 'run sync_production_mcp.">MCP failed</span>' in dashboard
    assert 'Infrastructure tools work.">MCP n/a</span>' in dashboard


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_wal_panel_renders_zero_counts():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(dashboard, name)
        for name in ("esc", "walDuration", "renderWalStatus")
    )
    harness = (
        functions
        + r"""
var elements = {'prod-wal': {innerHTML: ''}};
// textContent follows the DOM: null clears it, anything else is stringified.
var document = {
  getElementById: function (id) { return elements[id]; },
  createElement: function () {
    var text = '';
    return {
      set textContent(value) { text = value == null ? '' : String(value); },
      get innerHTML() {
        return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
      }
    };
  }
};
function fmtBytes(n) { return n + ' B'; }
var _walBusy = false;
var base = {
  configured: true, status: 'ok', detail: 'Archiving is idle', pg_status: 'running',
  ready_count: 0, ready_bytes: 0, guard: {}, sampled_at: 0
};
var _walStatus = Object.assign({}, base, {
  restart_count: 0,
  archiver: {archived_count: 0, failed_count: 0, last_archived_time: null}
});
renderWalStatus();
var zeros = elements['prod-wal'].innerHTML;
_walStatus = Object.assign({}, base, {
  archiver: {}, storage: {status: 'ok'}, preflight: {status: 'ok'}
});
renderWalStatus();
var missing = elements['prod-wal'].innerHTML;
_walStatus = Object.assign({}, base, {
  archiver: {last_archived_time: '2026-10-17T11:54:14.5+00:00'}
});
renderWalStatus();
process.stdout.write(JSON.stringify({
  zeros: zeros, missing: missing, archived: elements['prod-wal'].innerHTML,
  local: new Date('2026-10-17T11:54:14.5+00:00').toLocaleString()
}));
"""
    )

    result = _run_node(harness)

    for label in ("Archived", "Failed attempts", "PG restarts"):
        assert f"{label}: <strong>0</strong>" in result["zeros"]
        assert f"{label}: <strong>—</strong>" in result["missing"]
    assert "Queue: <strong>0 segments · 0 B</strong>" in result["zeros"]
    assert "Storage probe: <strong>—</strong>" in result["missing"]
    assert "Last startup check: <strong>ok</strong>" in result["missing"]
    assert "undefined" not in result["missing"]
    assert "null" not in result["missing"]
    assert f"Last archive: <strong>{result['local']}</strong>" in result["archived"]


# References the dashboard has to read exactly as the server does: official
# tags, custom registries, versioned repository names, and the ones that carry
# no Odoo version at all (a calendar tag, a product version of its own, a
# repository and tag that disagree).
_IMAGE_REFERENCES = (
    "odoo:19.0",
    "odoo:18.0-20250101",
    "odoo:latest",
    "odoo",
    "",
    "registry.example:5000/acme/odoo-ee:17.0-custom",
    "ghcr.io/acme/odoo-16",
    "ghcr.io/acme/odoo-16:latest",
    "ghcr.io/acme/odoo-stack:2.0",
    "ghcr.io/acme/platform:latest",
    "postgres:16",
    "odoo:saas~19.1",
    "acme/odoo-15:16.0",
    "odoo-registry.example/postgres:16",
    "oduist/customer_odoo",
    "odoo:2024.3",
    "odoo:19.0@sha256:dead",
    "localhost:5000/odoo:18.0",
    # Neither a digest's hex nor a registry port is a version tag.
    "odoo@sha256:" + "9" * 64,
    "registry:5000/odoo",
    "acme/odoo:20260910",
)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_dashboard_reads_an_images_odoo_version_exactly_as_the_server_does():
    """The branch guess must not outgrow odoo_version.major_from_image_reference.

    The dashboard carries its own copy of that heuristic (it runs before any
    container exists), and a copy that drifts would offer branches for versions
    the server never agrees are there.
    """
    from oduflow.odoo_version import major_from_image_reference

    source = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(source, name)
        for name in ("_plausibleOdooMajor", "_imagePath", "odooMajorFromImage")
    )
    result = _run_node(
        _js_var(source, "ODOO_MAJOR_MIN")
        + "\n"
        + _js_var(source, "ODOO_MAJOR_MAX")
        + "\n"
        + functions
        + "\nvar images = "
        + json.dumps(list(_IMAGE_REFERENCES))
        + ";\n"
        """
        var majors = {};
        images.forEach(function (image) { majors[image] = odooMajorFromImage(image); });
        console.log(JSON.stringify(majors));
        """
    )

    assert result == {
        image: major_from_image_reference(image) for image in _IMAGE_REFERENCES
    }


# A field stand-in for the branch inputs: value, placeholder and attributes,
# plus the class the delegated input handler looks for.
_JS_BRANCH_FIELD = """
function field(value) {
  return {
    value: value, placeholder: 'branch', attributes: {},
    classList: {contains: function (c) { return c === 'branch-input'; }},
    hasAttribute: function (k) { return Object.hasOwn(this.attributes, k); },
    setAttribute: function (k, v) { this.attributes[k] = v; },
    removeAttribute: function (k) { delete this.attributes[k]; }
  };
}
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_extra_addons_branches_are_guessed_from_the_image_but_never_overwrite_a_choice():
    source = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(source, name)
        for name in (
            "_plausibleOdooMajor",
            "_imagePath",
            "odooMajorFromImage",
            "odooBranchCandidates",
            "extraRepoBranchesKnown",
            "extraRepoBranchChoices",
            "_tsetBranchOptions",
            "extraRepoBranchNames",
            "_extraReposByName",
            "updateExtraRepoStatus",
            "autofillExtraBranches",
            "markExtraBranchEdited",
        )
    )
    harness = (
        _js_var(source, "ODOO_MAJOR_MIN")
        + "\n"
        + _js_var(source, "ODOO_MAJOR_MAX")
        + "\n"
        + _js_var(source, "EXTRA_REPO_PICKERS")
        + _JS_BRANCH_FIELD
        + """
        var image = {value: 'odoo:19.0'};
        var status = {textContent: '', hidden: true};
        var document = {getElementById: function (id) {
          return id === 'cr-image' ? image : status;
        }};
        var cachedExtraRepos = [
          // Only the remote list is known: nothing downloaded yet.
          {name: 'ready', available_branches: ['origin/18.0', 'origin/19.0'],
           available_known: true},
          {name: 'enterprise', available_branches: ['18.0', '19.0', 'saas-19.1'],
           available_known: true},
          {name: 'behind', branches: ['17.0', '18.0'], available_known: true},
          // Registered before the remote list was stored: no branches known.
          {name: 'unknown', branches: [], available_branches: [],
           available_known: false},
          {name: 'typed', available_branches: ['19.0'], available_known: true},
          {name: 'cleared', available_branches: ['18.0', '19.0'], available_known: true},
          {name: 'unticked', available_branches: ['18.0', '19.0'], available_known: true}
        ];
        var inputs = {
          ready: field(''), enterprise: field(''), behind: field(''),
          unknown: field(''), typed: field('18.0-custom'), cleared: field(''),
          unticked: field('')
        };
        var rows = Object.keys(inputs).map(function (name) {
          var cb = {value: name, checked: name !== 'unticked'};
          return {
            hidden: false,
            querySelector: function (sel) {
              return sel === '.branch-input' ? inputs[name] : cb;
            }
          };
        });
        function _extraRepoRows() { return rows; }
        function type(name, value) {
          inputs[name].value = value;
          markExtraBranchEdited({target: inputs[name]});
        }
        function shape() {
          var out = {};
          Object.keys(inputs).forEach(function (name) {
            out[name] = [inputs[name].value, inputs[name].placeholder];
          });
          return out;
        }
        """
        + functions
        + """
        autofillExtraBranches('cr-extra');
        var guessed = shape();
        var note = status.textContent;

        // Typing in a row takes it out of the guesses for good, and so does
        // emptying one.
        type('ready', '19.0-hotfix');
        type('cleared', '');
        image.value = 'odoo:18.0';
        autofillExtraBranches('cr-extra');
        var rebuilt = shape();

        image.value = 'odoo:saas~19.1';
        autofillExtraBranches('cr-extra');
        var online = shape();

        image.value = 'ghcr.io/acme/platform:latest';
        autofillExtraBranches('cr-extra');
        console.log(JSON.stringify({
          guessed: guessed, note: note, rebuilt: rebuilt, online: online,
          cleared: shape(), noteCleared: status.textContent
        }));
        """
    )

    assert _run_node(harness) == {
        # Filled where the repo really carries 19.0; a repo that does not keeps
        # an empty field, and one whose branches are unknown only gets the
        # expected name as a placeholder. A branch already typed is left alone.
        "guessed": {
            "ready": ["19.0", "branch"],
            "enterprise": ["19.0", "branch"],
            "behind": ["", "branch"],
            "unknown": ["", "19.0"],
            "typed": ["18.0-custom", "branch"],
            "cleared": ["19.0", "branch"],
            "unticked": ["19.0", "branch"],
        },
        # Only the ticked repos are counted: the unticked guess is not mounted.
        "note": (
            "3 selected repos got their branch from the Odoo image "
            "(marked guessed); correct any that are wrong."
        ),
        # Another image revises the guesses and nothing else.
        "rebuilt": {
            "ready": ["19.0-hotfix", "branch"],
            "enterprise": ["18.0", "branch"],
            "behind": ["18.0", "branch"],
            "unknown": ["", "18.0"],
            "typed": ["18.0-custom", "branch"],
            "cleared": ["", "branch"],
            "unticked": ["18.0", "branch"],
        },
        # An online release only takes its own saas branch: the stable 19.0
        # does not stand in for it.
        "online": {
            "ready": ["19.0-hotfix", "branch"],
            "enterprise": ["saas-19.1", "branch"],
            "behind": ["", "branch"],
            "unknown": ["", "saas-19.1"],
            "typed": ["18.0-custom", "branch"],
            "cleared": ["", "branch"],
            "unticked": ["", "branch"],
        },
        # An image with no Odoo version in it leaves no guess behind either.
        "cleared": {
            "ready": ["19.0-hotfix", "branch"],
            "enterprise": ["", "branch"],
            "behind": ["", "branch"],
            "unknown": ["", "branch"],
            "typed": ["18.0-custom", "branch"],
            "cleared": ["", "branch"],
            "unticked": ["", "branch"],
        },
        "noteCleared": "",
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_saas_images_never_guess_a_branch_of_another_series():
    source = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(source, name)
        for name in (
            "_plausibleOdooMajor",
            "_imagePath",
            "odooMajorFromImage",
            "odooBranchCandidates",
        )
    )
    images = [
        "odoo:19.0",
        "odoo:saas~19.1",
        "acme/odoo-19:saas-19.2-custom",
        # A saas tag without its minor names no branch that exists.
        "odoo:saas~19",
        # The repository name and the saas tag disagree: no version at all.
        "acme/odoo-18:saas~19.1",
        "postgres:16",
    ]
    result = _run_node(
        _js_var(source, "ODOO_MAJOR_MIN")
        + "\n"
        + _js_var(source, "ODOO_MAJOR_MAX")
        + "\n"
        + functions
        + "\nvar images = "
        + json.dumps(images)
        + ";\n"
        """
        var out = {};
        images.forEach(function (image) { out[image] = odooBranchCandidates(image); });
        console.log(JSON.stringify(out));
        """
    )

    assert result == {
        "odoo:19.0": ["19.0", "19"],
        "odoo:saas~19.1": ["saas-19.1"],
        "acme/odoo-19:saas-19.2-custom": ["saas-19.2"],
        "odoo:saas~19": [],
        "acme/odoo-18:saas~19.1": [],
        "postgres:16": [],
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_template_settings_raw_json_round_trip_keeps_branch_guesses_marked():
    source = _DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _js_function(source, name)
        for name in ("_extraBranchMarks", "_restoreExtraBranchMarks")
    )
    harness = (
        _JS_BRANCH_FIELD
        + """
        function rowsOf(inputs) {
          return Object.keys(inputs).map(function (name) {
            var cb = {value: name, checked: true};
            return {querySelector: function (sel) {
              return sel === '.branch-input' ? inputs[name] : cb;
            }};
          });
        }
        var before = {
          guessed: field('19.0'), emptied: field(''), saved: field('main'),
          changed: field('19.0')
        };
        before.guessed.setAttribute('data-autofilled', '');
        before.changed.setAttribute('data-autofilled', '');
        before.emptied.setAttribute('data-edited', '');
        var current = rowsOf(before);
        function _extraRepoRows() { return current; }
        """
        + functions
        + """
        var marks = _extraBranchMarks('tset-extra');
        // Back from raw JSON: every row is rebuilt from the JSON values, and
        // one guess was edited there.
        var after = {
          guessed: field('19.0'), emptied: field(''), saved: field('main'),
          changed: field('19.0-custom')
        };
        current = rowsOf(after);
        _restoreExtraBranchMarks('tset-extra', marks);
        var out = {};
        Object.keys(after).forEach(function (name) {
          out[name] = Object.keys(after[name].attributes).sort();
        });
        console.log(JSON.stringify(out));
        """
    )

    assert _run_node(harness) == {
        "guessed": ["data-autofilled"],
        "emptied": ["data-edited"],
        "saved": [],
        # Edited in the JSON, so it is a saved value now.
        "changed": [],
    }
    # The marks go back on before the autofill runs, or the emptied field
    # would be refilled first; and the toggle hands them over both ways.
    render = _js_function(source, "_tsetRenderExtraAddons")
    assert render.index("_restoreExtraBranchMarks(") < render.index(
        "autofillExtraBranches("
    )
    toggle = _js_function(source, "toggleTemplateSettingsMode")
    assert "_templateSettingsBranchMarks = _extraBranchMarks('tset-extra')" in toggle
    assert "_tsetFillForm(parsed, _templateSettingsBranchMarks)" in toggle


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_create_modal_image_follows_the_template_that_filled_it():
    source = _DASHBOARD.read_text(encoding="utf-8")
    harness = (
        _js_function(source, "populateTemplateSelect")
        + "\n"
        + _js_function(source, "setCreateTemplateImage")
        + """
        var _createFromProduction = '';
        var _createTemplateImage = '';
        var cachedTemplates = [
          {template_name: 'a', odoo_image: 'odoo:18.0'},
          {template_name: 'b', odoo_image: 'odoo:19.0'},
          {template_name: 'bare'}
        ];
        var els = {
          'cr-template': {innerHTML: '', value: 'a'},
          'cr-image': {value: ''},
          'cr-repo': {value: 'kept'},
          'cr-git-user': {value: 'kept'},
          'cr-auto-install': {value: 'kept'}
        };
        var document = {
          getElementById: function (id) { return els[id]; },
          querySelectorAll: function () { return []; }
        };
        var esc = function (s) { return s; };
        var autofilledWith = [];
        function fillCreateTemplateEnvVars() {}
        function setCreateBaseBranch() {}
        function revealExtraRepos() {}
        function autofillExtraBranches() { autofilledWith.push(els['cr-image'].value); }
        var sel = els['cr-template'];
        function pick(name) { sel.value = name; sel.onchange(); return els['cr-image'].value; }
        var out = {};
        // Opened with the first template preselected: the server would run
        // its image for an empty field, so the field shows it.
        populateTemplateSelect();
        out.opened = els['cr-image'].value;
        out.switched = pick('b');
        out.bare = pick('bare');
        out.back = pick('a');
        els['cr-image'].value = 'acme/odoo:17.0-custom';
        out.typed = pick('b');
        // Opened from a template's card, which is the one preselected.
        els['cr-image'].value = 'odoo:19.0';
        _createTemplateImage = 'odoo:19.0';
        sel.value = 'a';
        populateTemplateSelect('b');
        out.fromCard = [sel.value, els['cr-image'].value];
        // A production source keeps its own image, whatever is preselected.
        _createFromProduction = 'prod';
        _createTemplateImage = '';
        els['cr-image'].value = 'odoo:16.0';
        populateTemplateSelect();
        out.fromProduction = els['cr-image'].value;
        out.autofilledWith = autofilledWith;
        console.log(JSON.stringify(out));
        """
    )

    assert _run_node(harness) == {
        "opened": "odoo:18.0",
        # The previous template's image would run the new template's database
        # on the wrong Odoo and guess its branches from it.
        "switched": "odoo:19.0",
        "bare": "",
        "back": "odoo:18.0",
        # One the user typed stays.
        "typed": "acme/odoo:17.0-custom",
        "fromCard": ["b", "odoo:19.0"],
        "fromProduction": "odoo:16.0",
        # Branches are guessed after the image is settled, from that image.
        "autofilledWith": [
            "odoo:18.0",
            "odoo:19.0",
            "",
            "odoo:18.0",
            "acme/odoo:17.0-custom",
            "odoo:19.0",
        ],
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_image_typing_revises_branch_guesses_once_it_pauses():
    source = _DASHBOARD.read_text(encoding="utf-8")
    harness = (
        _js_var(source, "_extraAutofillTimers")
        + "\n"
        + _js_function(source, "scheduleExtraBranchAutofill")
        + """
        var pending = {};
        var nextId = 1;
        function setTimeout(fn) { var id = nextId++; pending[id] = fn; return id; }
        function clearTimeout(id) { delete pending[id]; }
        var runs = [];
        function autofillExtraBranches(prefix) { runs.push(prefix); }
        // Three keystrokes in the create modal, one in template settings.
        scheduleExtraBranchAutofill('cr-extra');
        scheduleExtraBranchAutofill('cr-extra');
        scheduleExtraBranchAutofill('cr-extra');
        scheduleExtraBranchAutofill('tset-extra');
        var before = runs.length;
        Object.keys(pending).forEach(function (id) { pending[id](); });
        console.log(JSON.stringify({before: before, runs: runs}));
        """
    )

    assert _run_node(harness) == {"before": 0, "runs": ["cr-extra", "tset-extra"]}
    # Leaving the field runs it at once, so a submit never sees stale guesses.
    for prefix, field in (("cr-extra", "cr-image"), ("tset-extra", "tset-image")):
        markup = source[source.index(f'id="{field}"') :]
        markup = markup[: markup.index(">")]
        assert f"oninput=\"scheduleExtraBranchAutofill('{prefix}')\"" in markup
        assert f"onchange=\"autofillExtraBranches('{prefix}')\"" in markup


def test_guessed_branches_are_marked_in_their_own_row():
    # Status is never conveyed by color alone: the mark is a word, on ticked
    # rows only, keyed to the same attribute the autofill sets.
    source = _DASHBOARD.read_text(encoding="utf-8")
    rule = (
        '.form-group .check-item:has(> input[type="checkbox"]:checked)'
        ":has(> .branch-input[data-autofilled])::after {"
    )
    css = source[source.index(rule) :]
    css = css[: css.index("}")]
    assert 'content: "guessed";' in css


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_environment_menu_renders_groups_and_respects_environment_conditions():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    harness = (
        _js_function(dashboard, "renderEnvMenu")
        + r"""
function escAttr(value) { return String(value); }
var SCOPED_ENV = '';
var productionEnabled = true;
function _prodEnabled() { return productionEnabled; }
const assert = require('node:assert/strict');
const env = {
  branch: 'feature/test', note: '', local_path: '', protected: false,
  template_name: 'base', auto_refresh_template: true
};
function render(overrides = {}, allStopped = false, dis = '', showAgent = true) {
  return renderEnvMenu({...env, ...overrides}, allStopped, dis, showAgent);
}
function buttons(html) {
  return [...html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)].map(match => ({
    attrs: match[1], text: match[2].replace(/<[^>]*>/g, '')
  }));
}
function button(html, label) {
  const result = buttons(html).find(item => item.text.includes(label));
  assert.ok(result, `missing menu item: ${label}`);
  return result;
}
function pageNames(html) {
  return [...html.matchAll(/<div class="env-menu-page" data-env-menu-page="([^"]+)"([^>]*)>/g)]
    .map(match => ({name: match[1], attrs: match[2]}));
}
const full = render();
assert.match(full, /class="menu env-menu"/);
assert.match(full, /onclick="envMenuClick\(event\)"/);
assert.match(full, /onkeydown="envMenuKeydown\(event\)"/);
const pages = pageNames(full);
assert.deepEqual(pages.map(page => page.name), ['root', 'consoles', 'modules', 'access', 'management', 'data']);
assert.doesNotMatch(pages[0].attrs, /\bhidden\b/);
for (const page of pages.slice(1)) assert.match(page.attrs, /\bhidden\b/);
for (const group of ['Consoles', 'Modules', 'Access', 'Management', 'Data']) {
  const item = button(full, group);
  assert.match(item.attrs, /data-env-menu-target=/);
  assert.match(item.attrs, /aria-haspopup="menu"/);
  assert.match(item.attrs, /aria-expanded="false"/);
}
assert.equal(buttons(full).filter(item => /data-env-menu-target="root"/.test(item.attrs)).length, 5);
const rootMarker = 'data-env-menu-page="root">';
const rootStart = full.indexOf(rootMarker) + rootMarker.length;
const rootHtml = full.slice(rootStart).split('</div><div class="env-menu-page"', 1)[0];
assert.deepEqual(buttons(rootHtml).map(item => item.text.replace('&#8250;', '')),
  ['Info', 'Consoles', 'Modules', 'Access', 'Management', 'Data', 'Delete']);
for (const action of ['Info', 'Delete', 'Open console', 'Open SQL console', 'Agent CLI',
  'Install modules', 'Upgrade modules', 'MCP Access', 'Share UI', 'Add note',
  'Switch branch', 'Protect', 'Update', 'Auto-refresh data: On', 'New Template',
  'Promote to Production', 'Recreate']) button(full, action);
assert.match(button(full, 'Open console').attrs, /openConsole\('feature\/test'\)/);
assert.match(button(full, 'Delete').attrs, /doDelete\('feature\/test'\)/);
assert.ok(render({note: 'deploy carefully'}).includes('Edit note'));

const scoped = render();
SCOPED_ENV = 'feature/test';
const shared = render();
assert.deepEqual(pageNames(shared).map(page => page.name), ['root', 'consoles', 'modules', 'access']);
for (const absent of ['Management', 'Data', 'Delete', 'Share UI', 'Info', 'Add note', 'New Template']) {
  assert.equal(buttons(shared).some(item => item.text.includes(absent)), false, `scoped menu includes ${absent}`);
}
assert.ok(button(shared, 'MCP Access'));
assert.ok(button(shared, 'Agent CLI'));
assert.equal(buttons(shared).filter(item => /class="env-menu-group"/.test(item.attrs)).length, 3);
assert.ok(scoped.includes('Agent CLI'));

SCOPED_ENV = '';
productionEnabled = false;
const local = render({local_path: '/workspace'});
assert.equal(buttons(local).some(item => item.text.includes('Switch branch')), false);
assert.equal(buttons(local).some(item => item.text.includes('Promote to Production')), false);
assert.ok(button(local, 'Protect'));

productionEnabled = true;
const protectedMenu = render({protected: true}, false, '', false);
assert.equal(buttons(protectedMenu).some(item => item.text.includes('Agent CLI')), false);
assert.doesNotMatch(button(protectedMenu, 'Unprotect').attrs, /\bdisabled\b/);
for (const action of ['Update', 'Recreate', 'Delete']) {
  assert.match(button(protectedMenu, action).attrs, /\bdisabled\b/);
}
assert.equal(buttons(protectedMenu).some(item => item.text.includes('Protect')), false);

const stopped = render({}, true, '', false);
for (const action of ['Open console', 'Open SQL console', 'Install modules', 'Upgrade modules']) {
  assert.match(button(stopped, action).attrs, /\bdisabled\b/, `${action} should be disabled when stopped`);
}

const busy = render({}, false, 'disabled ', false);
for (const action of ['Install modules', 'Upgrade modules', 'Switch branch', 'Protect',
  'Update', 'New Template', 'Recreate', 'Delete']) {
  assert.match(button(busy, action).attrs, /\bdisabled\b/, `${action} should be disabled when busy`);
}
assert.equal(buttons(render({template_name: 'none'})).some(item => item.text.includes('Auto-refresh data')), false);
console.log(JSON.stringify({ok: true}));
"""
    )
    assert _run_node(harness) == {"ok": True}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_environment_menu_positioning_preserves_scroll_and_viewport_bounds():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    harness = (
        _js_function(dashboard, "positionEnvMenu")
        + r"""
const assert = require('node:assert/strict');
let closed = 0;
function closeMenus() { closed++; }
function makeMenu(viewport, triggerRect, naturalHeight) {
  const assignedMaxHeights = [];
  const trigger = {getBoundingClientRect: () => triggerRect};
  let width = 0;
  const menu = {
    parentElement: {querySelector: selector => selector === '.btn-more' ? trigger : null},
    scrollHeight: naturalHeight,
    offsetHeight: 0,
    clientHeight: 0,
    scrollTop: 120,
    style: {}
  };
  Object.defineProperty(menu.style, 'width', {
    set(value) { width = parseFloat(value); }, get() { return width + 'px'; }
  });
  Object.defineProperty(menu.style, 'maxHeight', {
    set(value) {
      assignedMaxHeights.push(parseFloat(value));
      if (parseFloat(value) >= naturalHeight) menu.scrollTop = 0;
    }, get() { return assignedMaxHeights.at(-1) + 'px'; }
  });
  menu.getBoundingClientRect = () => ({width});
  global.window = {visualViewport: viewport, innerWidth: viewport.width, innerHeight: viewport.height};
  return {menu, assignedMaxHeights};
}
function verifyCase(viewport, triggerRect, expected) {
  const {menu, assignedMaxHeights} = makeMenu(viewport, triggerRect, expected.naturalHeight);
  positionEnvMenu(menu);
  assert.equal(menu.style.width, expected.width + 'px');
  assert.equal(menu.style.left, expected.left + 'px');
  assert.equal(menu.style.top, expected.top + 'px');
  assert.equal(menu.style.maxHeight, expected.maxHeight + 'px');
  assert.ok(parseFloat(menu.style.left) >= viewport.offsetLeft + 8);
  assert.ok(parseFloat(menu.style.left) + expected.width <= viewport.offsetLeft + viewport.width - 8);
  assert.ok(menu.scrollTop === 120, 'repositioning must preserve the current scroll offset');
  assert.ok(assignedMaxHeights.every(height => height < expected.naturalHeight),
    'positioning must not temporarily expand max-height to the natural menu height');
}
const narrow = {width: 390, height: 400, offsetLeft: 0, offsetTop: 0};
verifyCase(narrow, {top: 20, bottom: 40, right: 385},
  {naturalHeight: 396, width: 240, left: 142, top: 44, maxHeight: 348});
verifyCase(narrow, {top: 300, bottom: 320, right: 385},
  {naturalHeight: 396, width: 240, left: 142, top: 8, maxHeight: 288});
const desktop = {width: 1440, height: 900, offsetLeft: 0, offsetTop: 0};
verifyCase(desktop, {top: 20, bottom: 40, right: 1435},
  {naturalHeight: 1000, width: 240, left: 1192, top: 44, maxHeight: 848});
assert.equal(closed, 0);
console.log(JSON.stringify({ok: true}));
"""
    )
    assert _run_node(harness) == {"ok": True}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_environment_menu_page_switching_clicks_and_keyboard_navigation():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    harness = (
        "\n".join(
            _js_function(dashboard, name)
            for name in ("showEnvMenuPage", "envMenuClick", "envMenuKeydown")
        )
        + r"""
const assert = require('node:assert/strict');
const document = {activeElement: null};
global.document = document;
let positioned = 0;
let closed = 0;
function positionEnvMenu() { positioned++; }
function closeMenus() { closed++; }
class Button {
  constructor(name, target = '', {disabled = false, group = false} = {}) {
    this.name = name;
    this.dataset = target ? {envMenuTarget: target} : {};
    this.disabled = disabled;
    this.group = group;
    this.attributes = {'aria-expanded': 'false'};
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  focus() { document.activeElement = this; }
  closest(selector) { return selector === '[data-env-menu-target]' && this.dataset.envMenuTarget ? this : null; }
}
class Page {
  constructor(name, buttons, hidden) {
    this.dataset = {envMenuPage: name};
    this.buttons = buttons;
    this.hidden = hidden;
  }
  querySelectorAll(selector) {
    return selector === 'button:not(:disabled)' ? this.buttons.filter(button => !button.disabled) : [];
  }
}
const info = new Button('Info');
const consolesGroup = new Button('Consoles', 'consoles', {group: true});
const modulesGroup = new Button('Modules', 'modules', {group: true});
const consoleBack = new Button('Back to root', 'root');
const openConsole = new Button('Open console');
const disabledConsole = new Button('Disabled action', '', {disabled: true});
const root = new Page('root', [info, consolesGroup, modulesGroup], false);
const consoles = new Page('consoles', [consoleBack, openConsole, disabledConsole], true);
const modulesBack = new Button('Back to root', 'root');
const install = new Button('Install modules');
const modules = new Page('modules', [modulesBack, install], true);
const pages = [root, consoles, modules];
const more = new Button('More');
const menu = {
  pages,
  scrollTop: 91,
  parentElement: {querySelector: selector => selector === '.btn-more' ? more : null},
  querySelectorAll(selector) {
    if (selector === '[data-env-menu-page]') return pages;
    if (selector === '[aria-haspopup="menu"]') return [consolesGroup, modulesGroup];
    if (selector === '[data-env-menu-target]') return [consolesGroup, modulesGroup, consoleBack, modulesBack];
    return [];
  },
  querySelector(selector) {
    if (selector === '[data-env-menu-page]:not([hidden])') return pages.find(page => !page.hidden) || null;
    const pageMatch = selector.match(/^\[data-env-menu-page="([^"]+)"\] button:not\(:disabled\)$/);
    if (pageMatch) {
      const page = pages.find(item => item.dataset.envMenuPage === pageMatch[1]);
      return page && page.querySelectorAll('button:not(:disabled)')[0] || null;
    }
    const targetMatch = selector.match(/^\[data-env-menu-target="([^"]+)"\]$/);
    if (targetMatch) return [consolesGroup, modulesGroup, consoleBack, modulesBack]
      .find(button => button.dataset.envMenuTarget === targetMatch[1]) || null;
    return null;
  }
};
function event(target, key) {
  return {target, currentTarget: menu, key, prevented: false, stopped: false,
    preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; }};
}

showEnvMenuPage(menu, 'modules', false);
assert.deepEqual(pages.map(page => page.hidden), [true, true, false]);
assert.equal(modulesGroup.attributes['aria-expanded'], 'true');
assert.equal(consolesGroup.attributes['aria-expanded'], 'false');
assert.equal(menu.scrollTop, 0);
assert.equal(positioned, 1);
assert.equal(document.activeElement, null, 'focusItem=false must preserve focus');
showEnvMenuPage(menu, 'root');
assert.deepEqual(pages.map(page => page.hidden), [false, true, true]);

const clickGroup = event(consolesGroup);
envMenuClick(clickGroup);
assert.equal(clickGroup.stopped, true);
assert.deepEqual(pages.map(page => page.hidden), [true, false, true]);
assert.equal(document.activeElement, consoleBack);
assert.equal(consolesGroup.attributes['aria-expanded'], 'true');
const actionClick = event(openConsole);
envMenuClick(actionClick);
assert.equal(actionClick.stopped, false, 'action clicks must bubble to closeMenus');
const clickBack = event(consoleBack);
envMenuClick(clickBack);
assert.equal(clickBack.stopped, true);
assert.deepEqual(pages.map(page => page.hidden), [false, true, true]);
assert.equal(document.activeElement, consolesGroup);

consolesGroup.focus();
const right = event(consolesGroup, 'ArrowRight');
envMenuKeydown(right);
assert.equal(right.prevented, true);
assert.equal(right.stopped, true);
assert.deepEqual(pages.map(page => page.hidden), [true, false, true]);
assert.equal(document.activeElement, consoleBack);
let down = event(consoleBack, 'ArrowDown');
envMenuKeydown(down);
assert.equal(document.activeElement, openConsole);
down = event(openConsole, 'ArrowDown');
envMenuKeydown(down);
assert.equal(document.activeElement, consoleBack, 'ArrowDown wraps and skips disabled items');
const up = event(consoleBack, 'ArrowUp');
envMenuKeydown(up);
assert.equal(document.activeElement, openConsole, 'ArrowUp wraps');
const home = event(openConsole, 'Home');
envMenuKeydown(home);
assert.equal(document.activeElement, consoleBack);
const end = event(consoleBack, 'End');
envMenuKeydown(end);
assert.equal(document.activeElement, openConsole);
const left = event(openConsole, 'ArrowLeft');
envMenuKeydown(left);
assert.deepEqual(pages.map(page => page.hidden), [false, true, true]);
assert.equal(document.activeElement, consolesGroup);

const rightAgain = event(consolesGroup, 'ArrowRight');
envMenuKeydown(rightAgain);
const escapePage = event(consoleBack, 'Escape');
envMenuKeydown(escapePage);
assert.deepEqual(pages.map(page => page.hidden), [false, true, true]);
assert.equal(document.activeElement, consolesGroup);
const escapeRoot = event(consolesGroup, 'Escape');
envMenuKeydown(escapeRoot);
assert.equal(closed, 1);
assert.equal(document.activeElement, more);
info.focus();
const tab = event(info, 'Tab');
envMenuKeydown(tab);
assert.equal(closed, 2);
assert.equal(document.activeElement, more, 'Tab close restores focus to More before default navigation');
assert.equal(tab.prevented, false, 'Tab must not be trapped');
assert.equal(tab.stopped, false, 'Tab must continue normally');
console.log(JSON.stringify({ok: true}));
"""
    )
    assert _run_node(harness) == {"ok": True}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_restore_and_rollback_show_health_and_version_warnings():
    source = _DASHBOARD.read_text(encoding="utf-8")
    program = "\n".join(
        _js_function(source, f) for f in ("_prodPost", "prodRestore", "prodRollback")
    )
    result = _run_node(
        program
        + """
var API_PRODUCTIONS = '/api/productions', notices = [], reply;
async function fetch() { return {}; }
async function readResult() { return reply; }
async function loadProductions() {}
async function promptDialog() { return 'erp'; }
async function confirmDialog() { return true; }
function showToast(message, error) { notices.push([message, !!error]); }
(async function() {
  reply = {ok:true, healthy:false, warning:'Odoo version mismatch'};
  await prodRestore('erp', 's1');
  reply = {ok:true, healthy:false, message:'Code reset. Check logs.'};
  await prodRollback('erp');
  reply = {ok:true, healthy:true, warning:'Newer version'};
  await prodRestore('erp', 's2');
  reply = {ok:true, healthy:true};
  await prodRollback('erp');
  await new Promise(resolve => setImmediate(resolve));
  console.log(JSON.stringify({notices}));
})();
"""
    )
    restore, rollback, warning, success = result["notices"]
    assert (
        restore[1]
        and "unhealthy" in restore[0]
        and "Odoo version mismatch" in restore[0]
    )
    assert rollback[1] and "unhealthy" in rollback[0]
    assert warning[1] and "Newer version" in warning[0]
    assert not success[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_public_odoo_poll_preserves_rejections_but_clears_network_errors():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    source = dashboard[
        dashboard.index("var _publicOdooBranch =") : dashboard.index(
            "var _shareBranch ="
        )
    ]
    result = _run_node(
        _js_function(dashboard, "isAmbiguousGatewayStatus")
        + _js_function(dashboard, "readResult")
        + source
        + """
const elements = {}, API = '/api';
const document = {getElementById: id => elements[id] ||= {value: '', style: {}}};
const setTimeout = () => null, updateEnvironmentAccess = () => {};
const replies = [
  {ok: false, error: 'Invalid hostname'},
  {ok: true, result: {status: 'published', provider: 'ngrok'}},
  {ok: true, result: {status: 'error', provider: 'ngrok', error: 'Agent stopped'}},
  new Error('Failed to fetch'),
  {ok: true, result: {status: 'published', provider: 'ngrok'}},
  {status: 504, text: async () => '<html>Gateway Time-out</html>'},
  {ok: true, result: {status: 'published', provider: 'ngrok'}}
];
const fetch = async () => {
  const reply = replies.shift();
  if (reply instanceof Error) throw reply;
  return reply.text ? reply : {status: reply.ok ? 200 : 400, text: async () => JSON.stringify(reply)};
};
(async () => {
  _publicOdooBranch = 'main';
  await publicOdooRequest('POST');
  await publicOdooRequest('GET');
  const error = elements['public-odoo-error'];
  const message = error.style.display === 'block' && error.textContent;
  await publicOdooRequest('GET');
  const updated = error.textContent;
  await publicOdooRequest('POST');
  await publicOdooRequest('GET');
  const cleared = error.style.display === 'none';
  await publicOdooRequest('POST');
  const timeout = error.textContent.includes('HTTP 504');
  await publicOdooRequest('GET');
  console.log(JSON.stringify({message, updated, cleared, timeout, recovered: error.style.display === 'none'}));
})();
"""
    )
    assert result == {
        "message": "Invalid hostname",
        "updated": "Invalid hostname",
        "cleared": True,
        "timeout": True,
        "recovered": True,
    }
