"""End-to-end tests for the push-based Odoo.sh template import endpoints."""

import hashlib
import io
import json
import os
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_import_odoo_script import (
    _add_submodule,
    _addons_path,
    _calls,
    _git,
    _git_repo,
    _home,
    _pinned_https_submodule,
    _run,
    _uploaded,
)

from oduflow import import_tokens
from oduflow.docker_ops import system_ops
from oduflow.extra_addons import resolve_extra_addons_path
from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings
from oduflow.web_ui import mount_web_ui


def _client(tmp_path):
    # No ui_password -> UI mounts without auth, so token endpoints are reachable.
    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team1"))
    settings = Settings(
        routing_mode="port",
        base_data_dir=str(tmp_path),
        teams={"1": team},
    )
    app = Starlette()
    mount_web_ui(app, lambda: settings, LockManager())
    return TestClient(app), settings, team


def _mint(client, template_name="zipfit"):
    r = client.post(
        "/api/templates/import-token", json={"template_name": template_name}
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    return data["token"], data


def _tar_bytes(members):
    """Build an in-memory tar. `members` maps arcname -> file content (bytes)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, content in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _stage_shell_uploads(client, hdr, run_dir):
    for url, _, body in _calls(run_dir):
        if "/addon?" in url:
            target = urlsplit(url)
            response = client.post(
                f"{target.path}?{target.query}",
                headers=hdr,
                content=body,
            )
            assert response.status_code == 200 and response.json()["complete"], (
                response.text
            )


def _addon_progress(client, hdr):
    return client.get("/api/templates/import/status", headers=hdr).json()["progress"]


def test_local_upload_preserves_nested_submodules_and_their_ignores(tmp_path):
    client, settings, team = _client(tmp_path)
    token, _ = _mint(client)
    hdr = {"Authorization": f"Bearer {token}"}
    staging = _stage_database(team)
    home = _home(tmp_path, with_filestore=False)
    checkout = _git_repo(home / "src/enterprise", {"app/__manifest__.py": "{}"})
    source = _git_repo(tmp_path / "lib", {"lib.py": "original"})
    lib = _add_submodule(checkout, source, "app/vendor/lib")
    dependency = _git_repo(tmp_path / "dependency", {"data.txt": "nested"})
    child = _add_submodule(lib, dependency, "dep")
    (checkout / ".gitignore").write_text("app/vendor/\n")
    (lib / "lib.py").write_text("local edits")
    (lib / ".gitignore").write_text(".env\n")
    (lib / ".env").write_text("private")
    (lib / "link").symlink_to(".env")
    (child / ".gitignore").write_text("*.txt\n")
    (child / "private.txt").write_text("private")

    proc, urls = _run(tmp_path, home, "--without-filestore", "--with-enterprise")
    assert proc.returncode == 0, proc.stderr
    assert len(_uploaded(urls)) == 1
    body = next(body for url, _, body in _calls(tmp_path) if "/addon?" in url)
    with tarfile.open(fileobj=io.BytesIO(body)) as archive:
        for member in archive:
            assert ".git" not in Path(member.name).parts
            assert Path(member.name).name not in {".env", "private.txt", "link"}
            assert not member.issym()

    _stage_shell_uploads(client, hdr, tmp_path)
    _finalize_with_mocks(
        settings, team, staging, addon_error_policy="strict", without_filestore=True
    )
    repo = Path(team.shared_repos_dir) / "enterprise"
    assert _git(repo, "show", "18.0:app/vendor/lib/lib.py") == "local edits"
    assert _git(repo, "show", "18.0:app/vendor/lib/dep/data.txt") == "nested"


@pytest.mark.parametrize("old_remote", [False, True])
def test_detached_https_submodule_finalizes_strictly_and_resumes(tmp_path, old_remote):
    client, settings, team = _client(tmp_path)
    token, _ = _mint(client)
    hdr = {"Authorization": f"Bearer {token}"}
    staging = Path(_stage_database(team))
    home = _home(tmp_path, with_filestore=False)
    checkout = _pinned_https_submodule(tmp_path, home)
    # README is tracked despite the ignore rule. The local credential is not.
    (checkout / ".gitignore").write_text("README.txt\n.env\n")
    (checkout / ".env").write_text("private")
    _addons_path(home, [checkout / "addons"])
    if old_remote:
        # A previous client announced the pinned checkout as a floating remote.
        response = client.post(
            "/api/templates/import/addon-remote",
            headers=hdr,
            json={
                "name": "vendor-pinned",
                "origin_url": "https://github.com/OCA/pinned.git",
                "branch": "HEAD",
            },
        )
        assert response.status_code == 200, response.text

    flags = ("--without-filestore", "--with-extra-addons")
    proc, urls = _run(
        tmp_path / "first", home, *flags, progress=_addon_progress(client, hdr)
    )
    assert proc.returncode == 0, proc.stderr
    assert len(_uploaded(urls)) == 1
    assert not any("/addon-remote" in url for url in urls)
    _stage_shell_uploads(client, hdr, tmp_path / "first")
    assert not (staging / "addons/vendor-pinned/.env").exists()
    assert not (staging / "addons/vendor-pinned/.git").exists()
    assert (
        staging / "addons/vendor-pinned/README.txt"
    ).read_bytes() == b"pinned checkout"
    assert (
        resolve_extra_addons_path(
            str(staging / "addons/vendor-pinned"), "vendor-pinned"
        )
        == "/mnt/extra-addons-vendor-pinned/addons"
    )
    assert _addon_progress(client, hdr)["remote_addons"] == []

    # Retry with fallback discovery and actual server progress after the upload.
    (home / ".config/odoo/odoo.conf").unlink()
    proc, urls = _run(
        tmp_path / "retry", home, *flags, progress=_addon_progress(client, hdr)
    )
    assert proc.returncode == 0, proc.stderr
    assert "vendor-pinned': already uploaded" in proc.stdout
    assert not any("/addon?" in url or "/addon-remote" in url for url in urls)

    result, _, _ = _finalize_with_mocks(
        settings,
        team,
        str(staging),
        addon_error_policy="strict",
        without_filestore=True,
    )
    assert result["template_db"] == "tdb"
    assert result["extra_addons"] == {"vendor-pinned": "18.0"}
    repo = Path(team.shared_repos_dir) / "vendor-pinned"
    files = _git(repo, "ls-tree", "-r", "--name-only", "18.0").splitlines()
    assert ".env" not in files
    assert ".oduflow-tracked-ignored" not in files
    assert _git(repo, "show", "18.0:README.txt") == "pinned checkout"
    assert _git(repo, "show", "18.0:addons/app_x/__manifest__.py") == "{}"


@pytest.mark.parametrize("configured", [False, True])
def test_addon_name_collisions_preserve_both_staged_descriptors_and_files(
    tmp_path, configured
):
    client, _, team = _client(tmp_path)
    token, _ = _mint(client)
    hdr = {"Authorization": f"Bearer {token}"}
    home = _home(tmp_path, with_filestore=False)
    src = home / "src"
    alias = "enterprise-" + hashlib.sha256(b"user/enterprise").hexdigest()[:12]
    checkout_paths = [
        "enterprise",
        "themes",
        "user/enterprise",
        "user/themes",
        f"user/{alias}",
        "user/vendor/tools",
        "user/vendor-tools",
    ]
    for path in checkout_paths:
        checkout = src / path
        (checkout / "odoo_module").mkdir(parents=True)
        (checkout / "odoo_module/__manifest__.py").write_text("{}")
        (checkout / "marker.txt").write_text(path)
        _git(checkout, "init", "-b", "18.0")
    if configured:
        _addons_path(home, [src / path for path in reversed(checkout_paths)])
    flags = (
        "--without-filestore",
        "--with-extra-addons",
        "--with-enterprise",
        "--with-themes",
    )
    progress = {"manifest": True, "dump": True}

    proc, urls = _run(tmp_path / "first", home, *flags, progress=progress)
    assert proc.returncode == 0, proc.stderr
    assert len(_uploaded(urls)) == len(checkout_paths)
    _stage_shell_uploads(client, hdr, tmp_path / "first")

    staging = Path(team.get_import_staging_dir("zipfit"))
    entries = json.loads((staging / "addons.json").read_text())
    assert len(entries) == len(checkout_paths)
    by_path = {
        (staging / "addons" / entry["name"] / "marker.txt").read_text(): entry
        for entry in entries
    }
    assert set(by_path) == set(checkout_paths)
    for path, entry in by_path.items():
        assert entry["kind"] == "local"
        assert entry["category"] == ("extra" if path.startswith("user/") else path)
        if path in ("enterprise", "themes"):
            assert entry["name"] == path
    assert by_path[f"user/{alias}"]["name"] == alias
    for path in (
        "user/enterprise",
        "user/themes",
        "user/vendor/tools",
        "user/vendor-tools",
    ):
        assert by_path[path]["name"] not in {
            "enterprise",
            "themes",
            alias,
            "vendor-tools",
        }

    # Change discovery modes on retry to verify the same repository names are used.
    conf = _addons_path(home, [src / path for path in checkout_paths])
    if configured:
        conf.unlink()
    progress = {**_addon_progress(client, hdr), **progress}
    proc, urls = _run(tmp_path / "retry", home, *flags, progress=progress)
    assert proc.returncode == 0, proc.stderr
    assert _uploaded(urls) == []
    assert proc.stdout.count("already uploaded, skipping") == len(entries) + 2
    assert json.loads((staging / "addons.json").read_text()) == entries


@pytest.mark.parametrize("category", ["extra", ""])
def test_legacy_reserved_addon_upload_requires_new_import(tmp_path, category):
    client, _, _ = _client(tmp_path)
    token, _ = _mint(client)
    hdr = {"Authorization": f"Bearer {token}"}
    response = client.post(
        f"/api/templates/import/addon?name=enterprise&category={category}",
        headers=hdr,
        content=_tar_bytes({"enterprise/content": b"ambiguous"}),
    )
    assert response.status_code == 200, response.text
    home = _home(tmp_path, with_filestore=False)
    progress = {**_addon_progress(client, hdr), "manifest": True, "dump": True}

    proc, urls = _run(
        tmp_path, home, "--without-filestore", "--with-enterprise", progress=progress
    )

    assert proc.returncode == 5
    assert "cannot identify the staged addon 'enterprise'" in proc.stderr
    assert "different template name" in proc.stderr
    assert not any("/finalize" in url for url in urls)


def test_import_script_served(tmp_path):
    client, _s, _t = _client(tmp_path)
    r = client.get("/import-odoo.sh")
    assert r.status_code == 200
    assert "PGDATABASE" in r.text
    assert "backup.daily" in r.text
    assert "finalize" in r.text
    assert "%{http_code}" in r.text
    assert "urllib.parse.quote" in r.text
    assert "Addon warnings" in r.text


def test_token_command_contains_server_and_token(tmp_path):
    client, _s, _t = _client(tmp_path)
    token, data = _mint(client)
    assert token in data["command"]
    assert "/import-odoo.sh" in data["command"]
    assert data["template_name"] == "zipfit"


def test_full_push_flow(tmp_path):
    client, _settings, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}

    # status: nothing done yet
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["manifest"] is False
    assert st["progress"]["filestore_chunks"] == []

    # manifest
    manifest = {
        "name": "zipfit-odoo-main-7950600",
        "odoo_branch": "18.0",
        "revision": "deadbeef",
        "repository": "git@github.com:zipfit/odoo.git",
        "installed_modules": {"standard": "base,web", "custom": "zipfit_x"},
        "backup_datetime_utc": "2026-07-02 02:09:47",
    }
    r = client.post(
        "/api/templates/import/manifest",
        headers=hdr,
        content=json.dumps(manifest).encode(),
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    staging = team.get_import_staging_dir("zipfit")
    meta = json.loads(open(os.path.join(staging, "metadata.json")).read())
    assert meta["odoo_image"] == "odoo:18.0"
    assert meta["source"] == "odoo.sh"
    assert meta["source_db"] == "zipfit-odoo-main-7950600"
    # Nothing touches the live template until finalize.
    assert not os.path.exists(team.get_template_dir("zipfit"))

    # dump (gzip bytes, contents irrelevant here)
    r = client.post(
        "/api/templates/import/dump", headers=hdr, content=b"\x1f\x8bFAKEGZIP"
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    assert os.path.isfile(os.path.join(staging, "dump.sql.gz"))

    # filestore chunk "ab"
    tar = _tar_bytes({"ab/abcdef0123": b"BLOBDATA"})
    r = client.post(
        "/api/templates/import/filestore?chunk=ab", headers=hdr, content=tar
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    extracted = os.path.join(staging, "filestore", "ab", "abcdef0123")
    assert open(extracted, "rb").read() == b"BLOBDATA"

    # status reflects progress
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["manifest"] is True
    assert st["progress"]["dump"] is True
    assert st["progress"]["filestore_chunks"] == ["ab"]

    # re-uploading the same chunk does not duplicate it (resume idempotency)
    client.post("/api/templates/import/filestore?chunk=ab", headers=hdr, content=tar)
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["filestore_chunks"] == ["ab"]

    # finalize (mock the heavy DB restore)
    with patch.object(
        system_ops,
        "finalize_imported_template",
        return_value={
            "status": "imported",
            "template_name": "zipfit",
            "template_db": "oduflow_template_1_zipfit",
            "restore_seconds": 1.2,
            "affected_envs": [],
            "remount_failures": [],
        },
    ) as fin:
        r = client.post("/api/templates/import/finalize", headers=hdr)
    assert r.status_code == 200 and r.json()["ok"] is True
    fin.assert_called_once()
    assert fin.call_args.kwargs["staging_dir"] == staging
    assert r.json()["result"]["template_db"] == "oduflow_template_1_zipfit"

    # token invalidated after finalize
    st = client.get("/api/templates/import/status", headers=hdr)
    assert st.json()["ok"] is False


def test_resume_survives_a_fresh_token(tmp_path):
    """Progress is derived from disk, so a brand-new token (minted after the
    previous one expired mid-upload) sees what already landed."""
    client, _s, _t = _client(tmp_path)
    token_a, _ = _mint(client, "zipfit")
    hdr_a = {"Authorization": f"Bearer {token_a}"}
    manifest = {"name": "db", "odoo_branch": "18.0", "installed_modules": {}}
    client.post(
        "/api/templates/import/manifest",
        headers=hdr_a,
        content=json.dumps(manifest).encode(),
    )
    client.post("/api/templates/import/dump", headers=hdr_a, content=b"gz")
    client.post(
        "/api/templates/import/filestore?chunk=00",
        headers=hdr_a,
        content=_tar_bytes({"00/x": b"y"}),
    )

    # A different token for the same template still reports the staged progress.
    token_b, _ = _mint(client, "zipfit")
    st = client.get(
        "/api/templates/import/status",
        headers={"Authorization": f"Bearer {token_b}"},
    ).json()
    assert st["progress"]["manifest"] is True
    assert st["progress"]["dump"] is True
    assert st["progress"]["filestore_chunks"] == ["00"]


class _Clock:
    """Stands in for the ``time`` module inside ``import_tokens``."""

    def __init__(self, now=1_000_000.0):
        self.now = now

    def time(self):
        return self.now


_STATUS = "/api/templates/import/status"


def _chunk(client, hdr, name):
    return client.post(
        f"/api/templates/import/filestore?chunk={name}",
        headers=hdr,
        content=_tar_bytes({f"{name}/x": b"y"}),
    )


def test_active_import_outlives_the_idle_timeout(tmp_path):
    """#412: an upload that keeps sending data is not cut off at 15 minutes."""
    clock = _Clock()
    with patch.object(import_tokens, "time", clock):
        client, _s, _t = _client(tmp_path)
        token, minted = _mint(client)
        hdr = {"Authorization": f"Bearer {token}"}
        assert minted["expires_at"] == clock.now + 15 * 60
        assert minted["max_expires_at"] == clock.now + 24 * 60 * 60

        for i in range(8):  # a chunk every 10 minutes, 80 minutes in all
            clock.now += 10 * 60
            r = _chunk(client, hdr, f"{i:02x}")
            assert r.status_code == 200, r.text

        st = client.get(_STATUS, headers=hdr)
    assert st.status_code == 200, st.text
    assert st.json()["expires_at"] == clock.now + 15 * 60
    assert len(st.json()["progress"]["filestore_chunks"]) == 8


def test_a_chunk_slower_than_the_idle_timeout_keeps_the_token(tmp_path):
    # The token is checked when a request starts. A chunk whose body takes
    # 20 minutes to arrive must not leave the next request with a dead token.
    clock = _Clock()
    extract = system_ops.extract_filestore_chunk

    def slow_extract(*args, **kwargs):
        clock.now += 20 * 60
        return extract(*args, **kwargs)

    with (
        patch.object(import_tokens, "time", clock),
        patch.object(system_ops, "extract_filestore_chunk", slow_extract),
    ):
        client, _s, _t = _client(tmp_path)
        token, _ = _mint(client)
        hdr = {"Authorization": f"Bearer {token}"}
        assert _chunk(client, hdr, "00").status_code == 200
        clock.now += 60
        r = _chunk(client, hdr, "01")
    assert r.status_code == 200, r.text


def test_an_idle_token_expires_and_a_new_one_resumes(tmp_path):
    clock = _Clock()
    with patch.object(import_tokens, "time", clock):
        client, _s, _t = _client(tmp_path)
        token, _ = _mint(client)
        hdr = {"Authorization": f"Bearer {token}"}
        assert _chunk(client, hdr, "00").status_code == 200

        clock.now += 15 * 60 + 1
        # The client's retries keep hearing "expired" (401), never the
        # "unknown token" 404 that looked like a routing problem.
        for _ in range(3):
            r = _chunk(client, hdr, "01")
            assert r.status_code == 401
            assert "expired" in r.json()["error"]
            assert "Generate a new one from the dashboard" in r.json()["error"]

        token_b, _ = _mint(client)  # the same template
        hdr_b = {"Authorization": f"Bearer {token_b}"}
        st = client.get(_STATUS, headers=hdr_b)
        assert st.status_code == 200, st.text
        assert st.json()["progress"]["filestore_chunks"] == ["00"]
        assert _chunk(client, hdr_b, "01").status_code == 200
        # The old token still answers "expired" after the new mint.
        assert client.get(_STATUS, headers=hdr).status_code == 401


def test_an_unused_token_still_expires_after_15_minutes(tmp_path):
    clock = _Clock()
    with patch.object(import_tokens, "time", clock):
        client, _s, _t = _client(tmp_path)
        token, _ = _mint(client)
        clock.now += 15 * 60 + 1
        r = client.get(_STATUS, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    assert "expired" in r.json()["error"]


def test_activity_cannot_keep_a_token_past_24_hours(tmp_path):
    clock = _Clock()
    with patch.object(import_tokens, "time", clock):
        client, _s, _t = _client(tmp_path)
        token, _ = _mint(client)
        hdr = {"Authorization": f"Bearer {token}"}
        start = clock.now
        while True:
            clock.now += 14 * 60
            r = client.get(_STATUS, headers=hdr)
            if clock.now - start <= 24 * 60 * 60:
                assert r.status_code == 200, (clock.now - start, r.text)
            else:
                assert r.status_code == 401
                assert "expired" in r.json()["error"]
                break


def test_finalize_requires_manifest_and_dump(tmp_path):
    client, _s, _t = _client(tmp_path)
    token, _ = _mint(client)
    hdr = {"Authorization": f"Bearer {token}"}
    with patch.object(system_ops, "get_client") as docker_client:
        r = client.post("/api/templates/import/finalize", headers=hdr)
    docker_client.assert_not_called()
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert "Manifest and SQL dump" in r.json()["error"]


def test_invalid_chunk_rejected(tmp_path):
    client, _s, _t = _client(tmp_path)
    token, _ = _mint(client)
    hdr = {"Authorization": f"Bearer {token}"}
    r = client.post(
        "/api/templates/import/filestore?chunk=../evil", headers=hdr, content=b"x"
    )
    assert r.status_code == 400


def test_bad_token_rejected(tmp_path):
    client, _s, _t = _client(tmp_path)
    r = client.get(
        "/api/templates/import/status",
        headers={"Authorization": "Bearer not-a-real-token"},
    )
    assert r.json()["ok"] is False


def test_dump_chunked_upload(tmp_path):
    client, _s, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    payload = b"0123456789ABCDEFGHIJ"  # 20 bytes
    total = len(payload)

    r = client.post(
        f"/api/templates/import/dump?offset=0&total={total}",
        headers=hdr,
        content=payload[:12],
    )
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["complete"] is False and j["received"] == 12

    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["dump"] is False
    assert st["progress"]["dump_bytes"] == 12

    r = client.post(
        f"/api/templates/import/dump?offset=12&total={total}",
        headers=hdr,
        content=payload[12:],
    )
    assert r.json()["complete"] is True
    staging = team.get_import_staging_dir("zipfit")
    assert open(os.path.join(staging, "dump.sql.gz"), "rb").read() == payload

    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["dump"] is True
    assert st["progress"]["dump_bytes"] == total

    # Idempotent: a re-sent final chunk after completion just reports complete.
    r = client.post(
        f"/api/templates/import/dump?offset=12&total={total}",
        headers=hdr,
        content=payload[12:],
    )
    assert r.json()["complete"] is True


def test_dump_chunk_gap_returns_409(tmp_path):
    client, _s, _t = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    r = client.post(
        "/api/templates/import/dump?offset=5&total=20", headers=hdr, content=b"xxxxx"
    )
    assert r.status_code == 409
    assert r.json()["expected"] == 0


def test_dump_chunk_resume_from_reported_bytes(tmp_path):
    client, _s, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    payload = b"abcdefghijklmnop"  # 16 bytes
    total = len(payload)
    client.post(
        f"/api/templates/import/dump?offset=0&total={total}",
        headers=hdr,
        content=payload[:6],
    )
    # A fresh token (previous expired mid-upload) still sees progress on disk.
    token2, _ = _mint(client, "zipfit")
    hdr2 = {"Authorization": f"Bearer {token2}"}
    st = client.get("/api/templates/import/status", headers=hdr2).json()
    off = st["progress"]["dump_bytes"]
    assert off == 6
    r = client.post(
        f"/api/templates/import/dump?offset={off}&total={total}",
        headers=hdr2,
        content=payload[off:],
    )
    assert r.json()["complete"] is True
    staging = team.get_import_staging_dir("zipfit")
    assert open(os.path.join(staging, "dump.sql.gz"), "rb").read() == payload


def test_addon_chunked_upload(tmp_path):
    client, _s, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    tar = _tar_bytes({"enterprise_src/mod/__manifest__.py": b"{}"})
    total = len(tar)
    half = total // 2

    r = client.post(
        f"/api/templates/import/addon?name=enterprise&branch=18.0&offset=0&total={total}",
        headers=hdr,
        content=tar[:half],
    )
    assert r.json()["complete"] is False
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["addon_bytes"]["enterprise"] == half

    r = client.post(
        f"/api/templates/import/addon?name=enterprise&branch=18.0&offset={half}&total={total}",
        headers=hdr,
        content=tar[half:],
    )
    assert r.json()["complete"] is True
    staging = team.get_import_staging_dir("zipfit")
    assert os.path.isfile(
        os.path.join(staging, "addons", "enterprise", "mod", "__manifest__.py")
    )
    entries = json.loads(open(os.path.join(staging, "addons.json")).read())
    assert entries[0] == {
        "name": "enterprise",
        "kind": "local",
        "branch": "18.0",
        "origin_url": "",
        "category": "",
        "archive_bytes": total,
    }
    # A retry cannot use the client's proposed total as proof of receipt.
    retry = client.post(
        f"/api/templates/import/addon?name=enterprise&branch=18.0&offset={half}&total={total + 1}",
        headers=hdr,
        content=tar[half:],
    )
    assert retry.status_code == 409
    retry = client.post(
        f"/api/templates/import/addon?name=enterprise&branch=18.0&offset={half}&total={total}",
        headers=hdr,
        content=tar[half:],
    )
    assert retry.json()["received"] == total
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["addons"] == ["enterprise"]


def test_addon_upload_and_status(tmp_path):
    client, _s, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    tar = _tar_bytes({"enterprise_src/sale_ent/__manifest__.py": b"{}"})
    r = client.post(
        "/api/templates/import/addon?name=enterprise&branch=18.0&category=enterprise",
        headers=hdr,
        content=tar,
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    staging = team.get_import_staging_dir("zipfit")
    assert os.path.isfile(
        os.path.join(staging, "addons", "enterprise", "sale_ent", "__manifest__.py")
    )
    entries = json.loads(open(os.path.join(staging, "addons.json")).read())
    assert entries[0]["name"] == "enterprise"
    assert entries[0]["kind"] == "local"
    assert entries[0]["branch"] == "18.0"
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["addons"] == ["enterprise"]


def test_concurrent_addon_finalizers_are_serialized(tmp_path):
    client, _s, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    first_started = Event()
    release_first = Event()
    second_started = Event()
    state_lock = Lock()
    active = 0
    real_extract = system_ops.extract_addon_dir

    def extract(tar_path, addons_dir, name):
        nonlocal active
        with state_lock:
            active += 1
            if active == 2:
                second_started.set()
        try:
            if not first_started.is_set():
                first_started.set()
                assert release_first.wait(timeout=5)
            return real_extract(tar_path, addons_dir, name)
        finally:
            with state_lock:
                active -= 1

    staging = team.get_import_staging_dir("zipfit")
    uploads = {
        "enterprise": _tar_bytes({"enterprise_src/mod_a/__manifest__.py": b"{}"}),
        "themes": _tar_bytes({"themes_src/mod_b/__manifest__.py": b"{}"}),
    }
    with (
        client,
        patch.object(system_ops, "extract_addon_dir", side_effect=extract),
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        first = executor.submit(
            client.post,
            "/api/templates/import/addon?name=enterprise&branch=18.0",
            headers=hdr,
            content=uploads["enterprise"],
        )
        assert first_started.wait(timeout=2)
        second = executor.submit(
            client.post,
            "/api/templates/import/addon?name=themes&branch=18.0",
            headers=hdr,
            content=uploads["themes"],
        )
        deadline = time.monotonic() + 2
        staged_tars: list[str] = []
        while time.monotonic() < deadline:
            staged_tars = [
                name
                for name in os.listdir(staging)
                if name.startswith(".addon_") and name.endswith(".tar")
            ]
            if len(staged_tars) == 2:
                break
            time.sleep(0.01)
        try:
            assert len(staged_tars) == 2
            assert not second_started.wait(timeout=0.2)
        finally:
            release_first.set()

        assert first.result(timeout=2).status_code == 200
        assert second.result(timeout=2).status_code == 200

    entries = json.loads(open(os.path.join(staging, "addons.json")).read())
    assert {entry["name"] for entry in entries} == {"enterprise", "themes"}


def test_addon_remote_announce(tmp_path):
    client, _s, _t = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    r = client.post(
        "/api/templates/import/addon-remote",
        headers=hdr,
        json={
            "name": "oca-account-reconcile",
            "origin_url": "https://github.com/OCA/account-reconcile.git",
            "branch": "18.0",
        },
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["remote_addons"] == ["oca-account-reconcile"]


def test_addon_invalid_name_rejected(tmp_path):
    client, _s, _t = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    r = client.post(
        "/api/templates/import/addon?name=bad/name",
        headers=hdr,
        content=_tar_bytes({"x/y": b"z"}),
    )
    assert r.status_code == 400


def test_addon_remote_requires_origin(tmp_path):
    client, _s, _t = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    r = client.post(
        "/api/templates/import/addon-remote",
        headers=hdr,
        json={"name": "foo", "branch": "18.0"},
    )
    assert r.status_code == 400


def test_import_token_flags_in_command(tmp_path):
    from oduflow import import_tokens

    client, settings, _team = _client(tmp_path)
    r = client.post(
        "/api/templates/import-token",
        json={
            "template_name": "zipfit",
            "with_enterprise": True,
            "with_extra_addons": True,
            "addon_error_policy": "best_effort",
        },
    )
    data = r.json()
    assert "--with-enterprise" in data["command"]
    assert "--with-extra-addons" in data["command"]
    assert "--with-themes" not in data["command"]
    assert "--without-filestore" not in data["command"]
    _resolved_team, record = import_tokens.load_token(settings, data["token"])
    assert record["addon_error_policy"] == "best_effort"
    assert record["without_filestore"] is False


def test_import_token_without_filestore_flag_in_command(tmp_path):
    from oduflow import import_tokens

    client, settings, _team = _client(tmp_path)
    r = client.post(
        "/api/templates/import-token",
        json={"template_name": "zipfit", "without_filestore": True},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["command"].endswith(" --without-filestore")
    _resolved_team, record = import_tokens.load_token(settings, data["token"])
    assert record["without_filestore"] is True


def test_import_token_rejects_unknown_addon_policy(tmp_path):
    client, _settings, _team = _client(tmp_path)

    r = client.post(
        "/api/templates/import-token",
        json={
            "template_name": "zipfit",
            "addon_error_policy": "ignore_everything",
        },
    )

    assert r.status_code == 400
    assert "addon_error_policy" in r.json()["error"]


def test_finalize_uses_addon_policy_stored_in_token(tmp_path):
    client, _settings, team = _client(tmp_path)
    r = client.post(
        "/api/templates/import-token",
        json={
            "template_name": "zipfit",
            "addon_error_policy": "best_effort",
        },
    )
    token = r.json()["token"]
    staging = team.get_import_staging_dir("zipfit")
    os.makedirs(staging)
    with open(os.path.join(staging, "metadata.json"), "w") as f:
        f.write("{}")
    with open(os.path.join(staging, "dump.sql.gz"), "wb") as f:
        f.write(b"gz")

    with patch.object(
        system_ops,
        "finalize_imported_template",
        return_value={"template_name": "zipfit", "addon_warnings": []},
    ) as finalize:
        response = client.post(
            "/api/templates/import/finalize",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert finalize.call_args.kwargs["addon_error_policy"] == "best_effort"
    assert finalize.call_args.kwargs["without_filestore"] is False


def _finalize_request(client, team, token, query):
    """POST finalize over a staged manifest + dump, the engine mocked."""
    staging = team.get_import_staging_dir("zipfit")
    os.makedirs(staging)
    with open(os.path.join(staging, "metadata.json"), "w") as f:
        f.write("{}")
    with open(os.path.join(staging, "dump.sql.gz"), "wb") as f:
        f.write(b"gz")

    with patch.object(
        system_ops,
        "finalize_imported_template",
        return_value={"template_name": "zipfit", "addon_warnings": []},
    ) as finalize:
        response = client.post(
            f"/api/templates/import/finalize{query}",
            headers={"Authorization": f"Bearer {token}"},
        )
    return response, finalize


@pytest.mark.parametrize("value", ["1", "true", "YES"])
def test_finalize_passes_database_only_from_the_client(tmp_path, value):
    client, _settings, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")

    response, finalize = _finalize_request(
        client, team, token, f"?without_filestore={value}"
    )

    assert response.status_code == 200
    assert finalize.call_args.kwargs["without_filestore"] is True


def test_finalize_is_database_only_when_the_token_says_so(tmp_path):
    """A client run without the flag cannot turn a database-only token into a
    full import that would promote chunks left by an interrupted upload."""
    client, _settings, team = _client(tmp_path)
    r = client.post(
        "/api/templates/import-token",
        json={"template_name": "zipfit", "without_filestore": True},
    )

    response, finalize = _finalize_request(
        client, team, r.json()["token"], "?without_filestore=0"
    )

    assert response.status_code == 200
    assert finalize.call_args.kwargs["without_filestore"] is True


def test_finalize_rejects_an_unknown_database_only_value(tmp_path):
    client, _settings, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")

    response, finalize = _finalize_request(
        client, team, token, "?without_filestore=maybe"
    )

    assert response.status_code == 400
    assert "without_filestore" in response.json()["error"]
    finalize.assert_not_called()


def test_filestore_tar_zip_slip_is_skipped(tmp_path):
    dest = tmp_path / "fs"
    dest.mkdir()
    tar_path = tmp_path / "evil.tar"
    with tarfile.open(tar_path, "w") as tf:
        data = b"pwn"
        info = tarfile.TarInfo(name="../escape")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
        good = b"ok"
        info2 = tarfile.TarInfo(name="ab/file")
        info2.size = len(good)
        tf.addfile(info2, io.BytesIO(good))
    written = system_ops.extract_filestore_tar(str(tar_path), str(dest))
    assert written == 1
    assert (dest / "ab" / "file").read_bytes() == b"ok"
    assert not (tmp_path / "escape").exists()


def test_import_paths_do_not_bypass_auth_for_sibling_routes(tmp_path):
    """Regression: a public PREFIX /api/templates/import/ used to expose
    /api/templates/{name}/delete with name="import" without credentials. The
    ingest endpoints must be public as exact paths only."""
    team = TeamSettings(
        team_id="1", data_dir=str(tmp_path / "team1"), ui_password="secret"
    )
    settings = Settings(
        routing_mode="port", base_data_dir=str(tmp_path), teams={"1": team}
    )
    app = Starlette()
    mount_web_ui(app, lambda: settings, LockManager())
    client = TestClient(app)

    # Sibling route captured by {name}="import" must require auth.
    r = client.post("/api/templates/import/delete")
    assert r.status_code == 401

    # The token-authed ingest endpoint stays reachable without Basic auth: the
    # unknown-token answer comes from the endpoint, not the auth middleware.
    r = client.get(
        "/api/templates/import/status",
        headers={"Authorization": "Bearer " + "a" * 24},
    )
    assert r.status_code == 401
    assert r.json()["error"] == "Invalid or unknown import token."

    # Minting a token still requires the UI login.
    r = client.post("/api/templates/import-token", json={"template_name": "x"})
    assert r.status_code == 401


def test_existing_template_does_not_fake_resume(tmp_path):
    """Regression: progress must come from the staging dir, not the live
    template — otherwise re-importing into an existing template name skips
    every upload and finalize silently restores the OLD data."""
    client, _s, team = _client(tmp_path)
    tpl_dir = team.get_template_dir("zipfit")
    os.makedirs(os.path.join(tpl_dir, "filestore", "ab"))
    with open(team.get_template_metadata_path("zipfit"), "w") as f:
        f.write("{}")
    with open(os.path.join(tpl_dir, "dump.sql.gz"), "wb") as f:
        f.write(b"old")

    token, _ = _mint(client, "zipfit")
    st = client.get(
        "/api/templates/import/status",
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    assert st["progress"]["manifest"] is False
    assert st["progress"]["dump"] is False
    assert st["progress"]["filestore_chunks"] == []


def test_promoted_import_reports_live_artifacts_for_retry(tmp_path):
    """After promotion, a fresh token must skip re-uploading live artifacts."""
    client, _s, team = _client(tmp_path)
    staging = team.get_import_staging_dir("zipfit")
    os.makedirs(staging)
    open(os.path.join(staging, ".promoted"), "w").close()
    open(os.path.join(staging, ".filestore-promoted"), "w").close()
    tpl_dir = team.get_template_dir("zipfit")
    os.makedirs(os.path.join(tpl_dir, "filestore", "ab"))
    with open(team.get_template_metadata_path("zipfit"), "w") as f:
        f.write("{}")
    with open(os.path.join(tpl_dir, "dump.sql.gz"), "wb") as f:
        f.write(b"promoted")

    token, _ = _mint(client, "zipfit")
    st = client.get(
        "/api/templates/import/status",
        headers={"Authorization": f"Bearer {token}"},
    ).json()

    assert st["progress"]["manifest"] is True
    assert st["progress"]["dump"] is True
    assert st["progress"]["dump_bytes"] == len(b"promoted")
    assert st["progress"]["filestore_chunks"] == ["ab"]


def test_database_only_promotion_does_not_report_the_kept_filestore(tmp_path):
    """Only the dump was promoted: the live filestore is an older one, so a
    full retry must upload every chunk rather than skip its hash-directories."""
    client, _s, team = _client(tmp_path)
    staging = team.get_import_staging_dir("zipfit")
    os.makedirs(staging)
    open(os.path.join(staging, ".promoted"), "w").close()
    tpl_dir = team.get_template_dir("zipfit")
    os.makedirs(os.path.join(tpl_dir, "filestore", "ab"))
    with open(team.get_template_metadata_path("zipfit"), "w") as f:
        f.write("{}")
    with open(os.path.join(tpl_dir, "dump.sql.gz"), "wb") as f:
        f.write(b"promoted")

    token, _ = _mint(client, "zipfit")
    st = client.get(
        "/api/templates/import/status",
        headers={"Authorization": f"Bearer {token}"},
    ).json()

    assert st["progress"]["manifest"] is True
    assert st["progress"]["dump"] is True
    assert st["progress"]["filestore_chunks"] == []


def test_private_remote_addon_url_is_rejected(tmp_path):
    client, _s, _team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    r = client.post(
        "/api/templates/import/addon-remote",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "name": "private",
            "origin_url": "https://127.0.0.1/repo.git",
            "branch": "18.0",
        },
    )
    assert r.status_code == 400
    assert "blocked address" in r.json()["error"]


def test_corrupt_chunk_is_not_marked_complete(tmp_path):
    """Regression: a truncated/corrupt chunk tar must fail the request AND
    leave no chunk directory behind, so resume re-uploads it."""
    client, _s, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}

    r = client.post(
        "/api/templates/import/filestore?chunk=ab",
        headers=hdr,
        content=b"this is not a tar archive",
    )
    assert r.status_code == 500
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["filestore_chunks"] == []
    fs_dir = os.path.join(team.get_import_staging_dir("zipfit"), "filestore")
    assert not os.path.isdir(os.path.join(fs_dir, "ab"))

    # A good re-upload of the same chunk then completes it.
    r = client.post(
        "/api/templates/import/filestore?chunk=ab",
        headers=hdr,
        content=_tar_bytes({"ab/f": b"data"}),
    )
    assert r.status_code == 200
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["filestore_chunks"] == ["ab"]


def test_failed_tar_with_valid_archive_is_not_staged_until_retry(tmp_path):
    client, _s, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    url = "/api/templates/import/filestore?chunk=ab&trailer=1"
    incomplete = _tar_bytes({"ab/one": b"data"})
    assert client.post(url, headers=hdr, content=incomplete).status_code == 400
    st = client.get("/api/templates/import/status", headers=hdr).json()
    assert st["progress"]["filestore_chunks"] == []

    retry = _tar_bytes({"ab/one": b"data", "ab/two": b"other"})
    response = client.post(url, headers=hdr, content=retry + b"ODUFLOW-TAR-OK\n")
    assert response.status_code == 200
    chunk = Path(team.get_import_staging_dir("zipfit")) / "filestore" / "ab"
    assert (chunk / "two").read_bytes() == b"other"


def test_concurrent_filestore_retry_uses_unique_staging_tar(tmp_path):
    client, _s, team = _client(tmp_path)
    token, _ = _mint(client, "zipfit")
    hdr = {"Authorization": f"Bearer {token}"}
    tar = _tar_bytes({"ab/f": b"data"})
    first_started = Event()
    release_first = Event()
    real_extract = system_ops.extract_filestore_chunk

    def extract(tar_path, filestore_dir, chunk):
        first_started.set()
        assert release_first.wait(timeout=5)
        return real_extract(tar_path, filestore_dir, chunk)

    staging = team.get_import_staging_dir("zipfit")
    with (
        client,
        patch.object(
            system_ops, "extract_filestore_chunk", side_effect=extract
        ) as mocked,
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        first = executor.submit(
            client.post,
            "/api/templates/import/filestore?chunk=ab",
            headers=hdr,
            content=tar,
        )
        assert first_started.wait(timeout=2)
        retry = executor.submit(
            client.post,
            "/api/templates/import/filestore?chunk=ab",
            headers=hdr,
            content=tar,
        )
        deadline = time.monotonic() + 2
        staged_tars: list[str] = []
        while time.monotonic() < deadline:
            staged_tars = [
                name
                for name in os.listdir(staging)
                if name.startswith(".chunk_ab_") and name.endswith(".tar")
            ]
            if len(staged_tars) == 2:
                break
            time.sleep(0.01)
        try:
            assert len(staged_tars) == 2
        finally:
            release_first.set()

        assert first.result(timeout=2).status_code == 200
        assert retry.result(timeout=2).status_code == 200
        assert mocked.call_count == 1

    extracted = os.path.join(staging, "filestore", "ab", "f")
    assert open(extracted, "rb").read() == b"data"
    assert not any(name.startswith(".chunk_ab_") for name in os.listdir(staging))


def test_extract_filestore_chunk_missing_dir_fails_cleanly(tmp_path):
    """A tar that does not contain the expected <chunk>/ dir is rejected and
    leaves nothing behind."""
    import pytest

    from oduflow.errors import ExternalCommandError

    tar_path = tmp_path / "wrong.tar"
    with tarfile.open(tar_path, "w") as tf:
        info = tarfile.TarInfo(name="cd/file")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    fs = tmp_path / "fs"
    with pytest.raises(ExternalCommandError):
        system_ops.extract_filestore_chunk(str(tar_path), str(fs), "ab")
    assert not (fs / "ab").exists()
    assert not (fs / ".incoming_ab").exists()


def test_finalize_swaps_staging_into_template(tmp_path):
    """finalize_imported_template promotes the staged upload into the live
    template inside the remount guard and removes the staging dir."""
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team1"))
    settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})

    staging = team.get_import_staging_dir("zipfit")
    os.makedirs(os.path.join(staging, "filestore", "ab"))
    with open(os.path.join(staging, "filestore", "ab", "f"), "wb") as f:
        f.write(b"blob")
    with open(os.path.join(staging, "metadata.json"), "w") as f:
        json.dump({"odoo_version": "18.0"}, f)
    with open(os.path.join(staging, "dump.sql.gz"), "wb") as f:
        f.write(b"gz")

    # Pre-existing template content that must be replaced, not merged.
    tpl_dir = team.get_template_dir("zipfit")
    os.makedirs(os.path.join(tpl_dir, "filestore", "ff"))
    with open(os.path.join(tpl_dir, "dump.pgdump"), "wb") as f:
        f.write(b"old")

    remount = MagicMock(affected=[], failures=[], pinned=[])

    @contextmanager
    def fake_remount(*a, **kw):
        yield remount

    from oduflow.docker_ops import env_ops

    with (
        patch.object(system_ops, "get_client"),
        patch.object(system_ops, "_exec_sql", return_value=""),
        patch.object(env_ops, "remount_template_overlays", fake_remount),
        patch.object(system_ops, "get_odoo_uid_gid", return_value="101:101"),
        patch.object(system_ops, "chown_recursive"),
        patch.object(
            system_ops,
            "restore_import_database",
            return_value={"template_db": "tdb", "restore_seconds": 1.0},
        ),
    ):
        result = system_ops.finalize_imported_template(
            settings, team, "zipfit", staging_dir=staging
        )

    assert result["template_db"] == "tdb"
    assert result["addon_warnings"] == []
    fs = team.get_template_filestore_path("zipfit")
    assert open(os.path.join(fs, "ab", "f"), "rb").read() == b"blob"
    assert not os.path.exists(os.path.join(fs, "ff"))  # old filestore replaced
    assert not os.path.exists(os.path.join(tpl_dir, "dump.pgdump"))  # stale gone
    assert os.path.isfile(os.path.join(tpl_dir, "dump.sql.gz"))
    assert (
        json.load(open(team.get_template_metadata_path("zipfit")))["odoo_version"]
        == "18.0"
    )
    assert not os.path.exists(staging)  # staging cleaned up


def _finalize_with_mocks(settings, team, staging, *, reload_error=None, **kwargs):
    """Run finalize_imported_template with Docker and the DB restore mocked.

    Returns the result, the metadata handed to _update_template_sizes and the
    chown mock; ``reload_error`` makes the DB restore fail instead."""
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from oduflow.docker_ops import env_ops

    @contextmanager
    def fake_remount(*a, **kw):
        yield MagicMock(affected=[], failures=[], pinned=[])

    with (
        patch.object(system_ops, "get_client"),
        patch.object(system_ops, "_exec_sql", return_value=""),
        patch.object(env_ops, "remount_template_overlays", fake_remount),
        patch.object(system_ops, "get_odoo_uid_gid", return_value="101:101"),
        patch.object(system_ops, "chown_recursive") as chown,
        patch.object(system_ops, "_update_template_sizes") as sizes,
        patch.object(
            system_ops,
            "restore_import_database",
            return_value={"template_db": "tdb", "restore_seconds": 1.0},
            side_effect=reload_error,
        ),
    ):
        result = system_ops.finalize_imported_template(
            settings, team, "zipfit", staging_dir=staging, **kwargs
        )
    return result, sizes.call_args.args[3], chown


def _stage_database(team, *, leftover_chunk=False):
    staging = team.get_import_staging_dir("zipfit")
    os.makedirs(staging)
    with open(os.path.join(staging, "metadata.json"), "w") as f:
        json.dump({"odoo_version": "18.0"}, f)
    with open(os.path.join(staging, "dump.sql.gz"), "wb") as f:
        f.write(b"gz")
    if leftover_chunk:
        # Left by an earlier full upload that was interrupted.
        os.makedirs(os.path.join(staging, "filestore", "ab"))
        with open(os.path.join(staging, "filestore", "ab", "f"), "wb") as f:
            f.write(b"partial")
    return staging


def test_finalize_full_import_records_filestore(tmp_path):
    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team1"))
    settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})
    staging = _stage_database(team, leftover_chunk=True)

    result, metadata, chown = _finalize_with_mocks(settings, team, staging)

    fs = team.get_template_filestore_path("zipfit")
    assert os.path.isfile(os.path.join(fs, "ab", "f"))
    assert metadata["includes_filestore"] is True
    assert result["includes_filestore"] is True
    assert result["filestore"] == "imported"
    chown.assert_called_once()


@pytest.mark.parametrize("chunk", ["ab", "checklist"])
def test_finalize_resumes_after_chunk_rename(tmp_path, chunk):
    client, settings, team = _client(tmp_path)
    token, _ = _mint(client)
    staging = _stage_database(team)
    staged = Path(staging) / "filestore"
    (staged / chunk).mkdir(parents=True)
    (staged / chunk / "f").write_bytes(b"blob")
    # The server stopped between renaming the chunk and cleaning up its parent.
    (staged / f".incoming_{chunk}").mkdir()
    status = client.get(
        "/api/templates/import/status", headers={"Authorization": f"Bearer {token}"}
    ).json()
    assert status["progress"]["filestore_chunks"] == [chunk]

    result, _, _ = _finalize_with_mocks(
        settings, team, staging, expected_chunks={chunk}
    )

    live = Path(team.get_template_filestore_path("zipfit"))
    assert list(live.iterdir()) == [live / chunk]
    assert (live / chunk / "f").read_bytes() == b"blob"
    assert result["filestore"] == "imported"


def test_finalize_empty_inventory_replaces_old_filestore_atomically(tmp_path):
    _, settings, team = _client(tmp_path)
    staging = _stage_database(team)
    live = Path(team.get_template_filestore_path("zipfit"))
    (live / "ff").mkdir(parents=True)
    old = live / "ff" / "old"
    old.write_bytes(b"old")

    def fail_swap(*args):
        assert list(live.iterdir()) == []
        raise RuntimeError("swap failed")

    with (
        patch.object(system_ops, "_publication_swap", fail_swap),
        pytest.raises(RuntimeError, match="swap failed"),
    ):
        _finalize_with_mocks(settings, team, staging, expected_chunks=set())
    assert old.read_bytes() == b"old"

    result, metadata, _ = _finalize_with_mocks(
        settings, team, staging, expected_chunks=set()
    )
    assert list(live.iterdir()) == []
    assert result["filestore"] == "imported"
    assert result["includes_filestore"] is False
    assert metadata["includes_filestore"] is False


@pytest.mark.parametrize(
    "options", [{}, {"without_filestore": True, "expected_chunks": set()}]
)
def test_finalize_without_filestore_upload_preserves_existing_files(tmp_path, options):
    _, settings, team = _client(tmp_path)
    staging = _stage_database(team)
    old = Path(team.get_template_filestore_path("zipfit")) / "ff" / "old"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old")

    result, _, _ = _finalize_with_mocks(settings, team, staging, **options)

    assert old.read_bytes() == b"old"
    assert result["filestore"] == "kept"


def test_finalize_database_only_keeps_live_filestore(tmp_path):
    """Staged chunks are not promoted as a partial filestore; the template's
    existing filestore stays, like the other database-only imports."""
    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team1"))
    settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})
    staging = _stage_database(team, leftover_chunk=True)
    fs = team.get_template_filestore_path("zipfit")
    os.makedirs(os.path.join(fs, "ff"))
    with open(os.path.join(fs, "ff", "old"), "wb") as f:
        f.write(b"old")

    result, metadata, chown = _finalize_with_mocks(
        settings, team, staging, without_filestore=True
    )

    assert result["template_db"] == "tdb"
    assert os.listdir(fs) == ["ff"]
    assert metadata["includes_filestore"] is True
    assert result["filestore"] == "kept"
    # Nothing in the kept filestore changed, so it is not walked again.
    chown.assert_not_called()
    tpl_dir = team.get_template_dir("zipfit")
    assert os.path.isfile(os.path.join(tpl_dir, "dump.sql.gz"))
    assert not os.path.exists(staging)


def test_finalize_database_only_new_template_has_empty_filestore(tmp_path):
    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team1"))
    settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})
    staging = _stage_database(team, leftover_chunk=True)

    result, metadata, chown = _finalize_with_mocks(
        settings, team, staging, without_filestore=True
    )

    fs = team.get_template_filestore_path("zipfit")
    assert os.path.isdir(fs)
    assert os.listdir(fs) == []
    assert metadata["includes_filestore"] is False
    assert metadata["odoo_version"] == "18.0"
    assert result["includes_filestore"] is False
    assert result["filestore"] == "none"
    chown.assert_called_once()  # the freshly created, empty filestore


def test_full_retry_after_database_only_promotion_reuploads_filestore(tmp_path):
    """A database-only finalize promotes the dump, then the restore fails.
    Re-running without the flag must re-upload the whole filestore: the kept
    one is not this import's, and a few uploaded chunks would otherwise
    replace it as the template's entire filestore."""
    client, settings, team = _client(tmp_path)
    staging = _stage_database(team)
    fs = team.get_template_filestore_path("zipfit")
    for prefix in ("00", "7f", "ff"):
        os.makedirs(os.path.join(fs, prefix))

    with pytest.raises(RuntimeError, match="restore failed"):
        _finalize_with_mocks(
            settings,
            team,
            staging,
            without_filestore=True,
            reload_error=RuntimeError("restore failed"),
        )

    token, _ = _mint(client, "zipfit")
    st = client.get(
        "/api/templates/import/status",
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    assert st["progress"]["dump"] is True
    assert st["progress"]["filestore_chunks"] == []
    assert sorted(os.listdir(fs)) == ["00", "7f", "ff"]


def test_finalize_can_retry_after_reload_failure_without_reupload(tmp_path):
    """A failed restore keeps the complete upload outside the live templates."""
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team1"))
    settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})
    staging = team.get_import_staging_dir("zipfit")
    os.makedirs(os.path.join(staging, "filestore", "ab"))
    with open(os.path.join(staging, "metadata.json"), "w") as f:
        json.dump({"odoo_version": "18.0"}, f)
    with open(os.path.join(staging, "dump.sql.gz"), "wb") as f:
        f.write(b"gz")

    remount = MagicMock(affected=[], failures=[], pinned=[])

    @contextmanager
    def fake_remount(*a, **kw):
        yield remount

    from oduflow.docker_ops import env_ops

    reload_results = [
        RuntimeError("temporary restore failure"),
        {"template_db": "tdb", "restore_seconds": 2.0},
    ]
    with (
        patch.object(system_ops, "get_client"),
        patch.object(system_ops, "_exec_sql", return_value=""),
        patch.object(env_ops, "remount_template_overlays", fake_remount),
        patch.object(system_ops, "get_odoo_uid_gid", return_value="101:101"),
        patch.object(system_ops, "chown_recursive"),
        patch.object(
            system_ops, "restore_import_database", side_effect=reload_results
        ) as reload,
    ):
        with pytest.raises(RuntimeError, match="temporary restore failure"):
            system_ops.finalize_imported_template(
                settings, team, "zipfit", staging_dir=staging
            )

        assert not os.path.exists(os.path.join(staging, ".promoted"))
        assert os.path.isdir(os.path.join(staging, "filestore", "ab"))
        assert os.path.isfile(os.path.join(staging, "dump.sql.gz"))
        assert not os.path.exists(team.get_template_dir("zipfit"))

        result = system_ops.finalize_imported_template(
            settings, team, "zipfit", staging_dir=staging
        )

    assert result["template_db"] == "tdb"
    assert reload.call_count == 2
    assert not os.path.exists(staging)


def test_retry_after_partially_received_range(tmp_path):
    client, _, team = _client(tmp_path)
    token, _ = _mint(client)
    hdr = {"Authorization": f"Bearer {token}"}
    for offset, body, expected in [
        (0, b"aaaa", 4),
        (4, b"bb", 6),
        (4, b"bbbb", 8),
        (4, b"bb", 8),
        (8, b"cccc", 12),
    ]:
        response = client.post(
            f"/api/templates/import/dump?offset={offset}&total=12",
            headers=hdr,
            content=body,
        )
        assert response.json()["received"] == expected
    assert (
        Path(team.get_import_staging_dir("zipfit")) / "dump.sql.gz"
    ).read_bytes() == b"aaaabbbbcccc"


@pytest.mark.parametrize("expected", ["ab,cd", "", "cd"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_incomplete_chunk_set_does_not_restore(tmp_path, expected, interrupted):
    client, _, team = _client(tmp_path)
    token, _ = _mint(client)
    staging = _stage_database(team, leftover_chunk=True)
    # An extraction in progress doesn't count as a completed chunk.
    partial = Path(staging) / "filestore" / ".incoming_cd" / "cd"
    if interrupted:
        partial.mkdir(parents=True)
    with patch.object(system_ops, "get_client") as docker:
        response = client.post(
            f"/api/templates/import/finalize?expected_chunks={expected}",
            headers={"Authorization": f"Bearer {token}"},
        )
    docker.assert_not_called()
    assert 400 <= response.status_code < 500
    assert "chunks" in response.json()["error"]
    assert os.path.exists(staging)
    if interrupted:
        assert partial.is_dir()


def test_published_generation_distinct_from_staged_backup(tmp_path):
    client, settings, team = _client(tmp_path)
    token, _ = _mint(client)
    hdr = {"Authorization": f"Bearer {token}"}
    staging = _stage_database(team, leftover_chunk=True)
    live = Path(team.get_template_metadata_path("zipfit"))
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_text(json.dumps({"backup_datetime_utc": "old"}))
    assert (
        client.post(
            "/api/templates/import/manifest",
            headers=hdr,
            json={"backup_datetime_utc": "new"},
        ).status_code
        == 200
    )
    status = client.get("/api/templates/import/status", headers=hdr).json()
    assert status["published_backup_datetime_utc"] == "old"
    assert status["progress"]["backup_datetime_utc"] == "new"
    result, _, _ = _finalize_with_mocks(settings, team, staging, expected_chunks={"ab"})
    assert result["backup_datetime_utc"] == "new"
