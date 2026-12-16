"""Download ZIP of an environment's branch (``oduflow.branch_archive``).

Runs real git against a throwaway checkout laid out where Oduflow keeps it
(``<workspaces>/<env>/repo``); only the Docker container lookup is stubbed.
The checkout is writable from inside the Odoo container, so most of these
tests plant something in ``.git`` and check that the archive neither runs it
nor follows it out of the checkout, nor reads the checkout once its private
object copy is made.
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import zipfile

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from oduflow import branch_archive
from oduflow.errors import (
    ExternalCommandError,
    NotFoundError,
    PrerequisiteNotMetError,
)
from oduflow.locking import LockManager
from oduflow.naming import get_repo_path
from oduflow.settings import Settings, TeamSettings
from oduflow.web_ui import mount_web_ui

ENV = "feature/zip"
_GIT_ENV = {
    "PATH": os.environ.get("PATH", os.defpath),
    "HOME": os.devnull,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(repo: str, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            repo,
            "-c",
            "user.email=t@example.com",
            "-c",
            "user.name=t",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
        env=_GIT_ENV,
    ).stdout.strip()


@pytest.fixture
def team(tmp_path) -> TeamSettings:
    return TeamSettings(team_id="1", data_dir=str(tmp_path / "team1"))


@pytest.fixture
def settings(tmp_path, team) -> Settings:
    return Settings(routing_mode="port", base_data_dir=str(tmp_path), teams={"1": team})


@pytest.fixture
def secret(tmp_path) -> str:
    """A host file outside the checkout that must never reach a ZIP."""
    path = tmp_path / "host-secret.txt"
    path.write_text("TOP SECRET\n")
    return str(path)


@pytest.fixture
def repo(team, secret) -> str:
    """The environment's managed checkout with one commit, then local noise:
    an uncommitted edit and an untracked file."""
    path = get_repo_path(ENV, team.workspaces_dir)
    os.makedirs(path)
    subprocess.run(["git", "init", "-q", "-b", ENV, path], check=True, env=_GIT_ENV)
    os.makedirs(os.path.join(path, "my_module"))
    with open(os.path.join(path, "my_module", "__manifest__.py"), "w") as f:
        f.write("{'name': 'My Module'}\n")
    with open(os.path.join(path, "notes.txt"), "w") as f:
        f.write("committed\n")
    with open(os.path.join(path, "skip.txt"), "w") as f:
        f.write("not exported\n")
    with open(os.path.join(path, ".gitattributes"), "w") as f:
        f.write("skip.txt export-ignore\n")
    os.symlink(secret, os.path.join(path, "secret-link"))
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    with open(os.path.join(path, "notes.txt"), "w") as f:
        f.write("uncommitted edit\n")
    with open(os.path.join(path, "untracked.txt"), "w") as f:
        f.write("untracked\n")
    return path


@pytest.fixture(autouse=True)
def _container(monkeypatch):
    """The environment container exists, belongs to the team, is git-backed."""
    labels: dict[str, str] = {}
    monkeypatch.setattr(
        branch_archive, "_environment_labels", lambda settings, team, env: labels
    )
    return labels


@pytest.fixture(autouse=True)
def _free_slots(monkeypatch):
    monkeypatch.setattr(branch_archive, "_active", {})


def _collect(source: branch_archive.ArchiveSource) -> bytes:
    async def run() -> bytes:
        try:
            await source.start()
            return b"".join([chunk async for chunk in source.stream()])
        finally:
            await source.aclose()

    return asyncio.run(run())


def _scratch_root(team) -> str:
    return os.path.join(team.data_dir, "archive_tmp")


def _scratch_left(team) -> list[str]:
    root = _scratch_root(team)
    return os.listdir(root) if os.path.isdir(root) else []


def _other_repo(tmp_path) -> str:
    """Another team's checkout, with content that must never reach a ZIP."""
    other = str(tmp_path / "other-team-repo")
    subprocess.run(["git", "init", "-q", other], check=True, env=_GIT_ENV)
    with open(os.path.join(other, "notes.txt"), "w") as f:
        f.write("OTHER TEAM\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "other")
    _git(other, "gc", "-q")
    return other


def _download(settings, team) -> tuple[branch_archive.ArchiveSource, zipfile.ZipFile]:
    source = branch_archive.resolve(settings, team, ENV)
    data = _collect(source)
    return source, zipfile.ZipFile(io.BytesIO(data))


# --- what the archive holds ---------------------------------------------------


def test_archive_is_the_checked_out_commit_and_nothing_else(settings, team, repo):
    head = _git(repo, "rev-parse", "HEAD")

    source, archive = _download(settings, team)

    assert source.commit == head
    assert source.filename == f"feature-zip-{head[:12]}.zip"
    prefix = f"feature-zip-{head[:12]}/"
    names = set(archive.namelist())
    assert names == {
        prefix,
        prefix + ".gitattributes",
        prefix + "my_module/",
        prefix + "my_module/__manifest__.py",
        prefix + "notes.txt",
        prefix + "secret-link",
    }
    # Committed content, not the uncommitted edit in the working tree.
    assert archive.read(prefix + "notes.txt") == b"committed\n"


def test_a_committed_symlink_is_archived_as_a_link_not_followed(
    settings, team, repo, secret
):
    _, archive = _download(settings, team)

    [entry] = [i for i in archive.infolist() if i.filename.endswith("/secret-link")]
    assert stat.S_ISLNK(entry.external_attr >> 16)
    assert archive.read(entry) == secret.encode()
    assert b"TOP SECRET" not in b"".join(archive.read(i) for i in archive.infolist())


def test_head_is_resolved_from_packed_refs_and_detached_heads(settings, team, repo):
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "pack-refs", "--all", "--prune")
    packed = branch_archive.resolve(settings, team, ENV)
    packed.close()
    assert packed.commit == head

    _git(repo, "checkout", "-q", "--detach")
    detached = branch_archive.resolve(settings, team, ENV)
    detached.close()
    assert detached.commit == head


def test_a_garbage_collected_checkout_is_archived(settings, team, repo):
    # Packs, pack .rev/.bitmap files, commit-graph, info/packs: only the packs
    # themselves are copied, and that is enough.
    _git(repo, "-c", "repack.writeBitmaps=true", "gc", "-q", "--aggressive")
    assert not [
        n for n in os.listdir(os.path.join(repo, ".git", "objects")) if len(n) == 2
    ]

    _, archive = _download(settings, team)

    assert any(n.endswith("/my_module/__manifest__.py") for n in archive.namelist())


def test_a_shallow_clone_is_archived(settings, team, tmp_path):
    upstream = str(tmp_path / "upstream")
    subprocess.run(
        ["git", "init", "-q", "-b", "main", upstream], check=True, env=_GIT_ENV
    )
    for text in ("first\n", "second\n"):
        with open(os.path.join(upstream, "notes.txt"), "w") as f:
            f.write(text)
        _git(upstream, "add", "-A")
        _git(upstream, "commit", "-q", "-m", text.strip())
    path = get_repo_path(ENV, team.workspaces_dir)
    os.makedirs(os.path.dirname(path))
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{upstream}", path],
        check=True,
        env=_GIT_ENV,
    )
    assert os.path.exists(os.path.join(path, ".git", "shallow"))

    source, archive = _download(settings, team)

    assert source.commit == _git(upstream, "rev-parse", "HEAD")
    assert archive.read(f"{source.name}/notes.txt") == b"second\n"


# --- a tampered .git ------------------------------------------------------------


def test_programs_configured_in_the_checkout_never_run(settings, team, repo, tmp_path):
    marker = tmp_path / "pwned"
    with open(os.path.join(repo, ".git", "config"), "a") as f:
        f.write(
            '[filter "evil"]\n'
            f'\tsmudge = "touch {marker}; cat"\n'
            "\trequired = true\n"
            "[core]\n"
            f'\tfsmonitor = "touch {marker}"\n'
        )
    with open(os.path.join(repo, ".git", "info", "attributes"), "w") as f:
        f.write("* filter=evil\n")
    # Control: git archive run in the checkout itself executes the filter.
    subprocess.run(
        ["git", "-C", repo, "archive", "--format=zip", "HEAD"],
        check=True,
        capture_output=True,
        env=_GIT_ENV,
    )
    assert marker.exists()
    marker.unlink()

    _, archive = _download(settings, team)

    assert not marker.exists()
    assert any(n.endswith("/notes.txt") for n in archive.namelist())


def test_a_git_dir_redirected_by_symlink_is_refused(settings, team, repo, tmp_path):
    other = _other_repo(tmp_path)
    git_dir = os.path.join(repo, ".git")
    os.rename(git_dir, git_dir + ".orig")
    os.symlink(os.path.join(other, ".git"), git_dir)

    with pytest.raises(PrerequisiteNotMetError, match=".git is redirected"):
        branch_archive.resolve(settings, team, ENV)
    assert branch_archive._active == {}
    assert _scratch_left(team) == []


def test_refs_redirected_by_symlink_are_refused(settings, team, repo, tmp_path):
    # Same branch name in another team's checkout: following the symlink would
    # hand out that team's commit id.
    other = _other_repo(tmp_path)
    _git(other, "branch", ENV)
    heads = os.path.join(repo, ".git", "refs", "heads")
    shutil.rmtree(heads)
    os.symlink(os.path.join(other, ".git", "refs", "heads"), heads)

    with pytest.raises(PrerequisiteNotMetError, match="a ref is redirected"):
        branch_archive.resolve(settings, team, ENV)


def test_an_object_store_borrowing_objects_is_refused(settings, team, repo, tmp_path):
    with open(os.path.join(repo, ".git", "objects", "info", "alternates"), "w") as f:
        f.write(str(tmp_path / "elsewhere" / "objects") + "\n")

    with pytest.raises(PrerequisiteNotMetError, match="borrows objects"):
        branch_archive.resolve(settings, team, ENV)


def test_a_whitelisted_symlink_or_fifo_in_the_object_store_is_refused(
    settings, team, repo, tmp_path
):
    objects = os.path.join(repo, ".git", "objects")
    pack_dir = os.path.join(objects, "pack")
    planted = os.path.join(pack_dir, "pack-" + "a" * 40 + ".pack")
    os.symlink("/etc/hostname", planted)
    with pytest.raises(PrerequisiteNotMetError, match="symlink or special file"):
        branch_archive.resolve(settings, team, ENV)
    os.unlink(planted)

    fifo = os.path.join(pack_dir, "pack-" + "b" * 40 + ".idx")
    os.mkfifo(fifo)
    with pytest.raises(PrerequisiteNotMetError, match="symlink or special file"):
        branch_archive.resolve(settings, team, ENV)
    os.unlink(fifo)

    loose = os.path.join(objects, "ff")
    other = _other_repo(tmp_path)
    os.symlink(os.path.join(other, ".git", "objects", "pack"), loose)
    with pytest.raises(PrerequisiteNotMetError, match="symlink or special file"):
        branch_archive.resolve(settings, team, ENV)
    assert branch_archive._active == {}
    assert _scratch_left(team) == []


def test_other_junk_in_the_object_store_is_ignored(settings, team, repo, tmp_path):
    objects = os.path.join(repo, ".git", "objects")
    other = _other_repo(tmp_path)
    os.symlink(os.path.join(other, ".git", "objects"), os.path.join(objects, "junk"))
    os.symlink("/etc/hostname", os.path.join(objects, "pack", "pack-x.pack"))
    os.symlink("/etc/hostname", os.path.join(objects, "info", "commit-graph"))
    os.mkfifo(os.path.join(objects, "tmp_obj_fifo"))

    _, archive = _download(settings, team)

    assert any(n.endswith("/notes.txt") for n in archive.namelist())


def test_the_checkout_is_not_read_once_its_objects_are_copied(
    settings, team, repo, tmp_path
):
    other = _other_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    source = branch_archive.resolve(settings, team, ENV)
    # Swap the whole store for symlinks into another team's checkout.
    objects = os.path.join(repo, ".git", "objects")
    other_objects = os.path.join(other, ".git", "objects")
    loose = next(n for n in os.listdir(objects) if len(n) == 2)
    shutil.rmtree(os.path.join(objects, loose))
    os.symlink(os.path.join(other_objects, "pack"), os.path.join(objects, loose))
    shutil.rmtree(os.path.join(objects, "pack"))
    os.symlink(os.path.join(other_objects, "pack"), os.path.join(objects, "pack"))
    os.rename(objects, objects + ".gone")
    os.symlink(other_objects, objects)

    archive = zipfile.ZipFile(io.BytesIO(_collect(source)))

    assert source.commit == head
    assert archive.read(f"{source.name}/notes.txt") == b"committed\n"
    assert b"OTHER TEAM" not in b"".join(archive.read(i) for i in archive.infolist())


def test_head_pointing_outside_refs_is_refused(settings, team, repo):
    with open(os.path.join(repo, ".git", "HEAD"), "w") as f:
        f.write("ref: ../../../etc/hostname\n")

    with pytest.raises(PrerequisiteNotMetError, match="modified outside"):
        branch_archive.resolve(settings, team, ENV)


def test_a_fifo_planted_as_head_does_not_block(settings, team, repo):
    head = os.path.join(repo, ".git", "HEAD")
    os.unlink(head)
    os.mkfifo(head)

    with pytest.raises(PrerequisiteNotMetError, match="Cannot resolve"):
        branch_archive.resolve(settings, team, ENV)


# --- refusals and resources --------------------------------------------------


def test_live_mounted_environment_is_refused(settings, team, repo, _container):
    _container["oduflow.local_path"] = "/home/dev/addons"

    with pytest.raises(PrerequisiteNotMetError, match="live-mounted"):
        branch_archive.resolve(settings, team, ENV)


def test_environment_without_checkout_is_not_found(settings, team):
    with pytest.raises(NotFoundError):
        branch_archive.resolve(settings, team, ENV)
    assert branch_archive._active == {}
    assert _scratch_left(team) == []


def test_a_git_file_instead_of_a_git_dir_is_not_found(settings, team, repo):
    git_dir = os.path.join(repo, ".git")
    os.rename(git_dir, git_dir + ".orig")
    with open(git_dir, "w") as f:
        f.write(f"gitdir: {git_dir}.orig\n")

    with pytest.raises(NotFoundError):
        branch_archive.resolve(settings, team, ENV)


def test_scratch_lives_in_the_team_data_dir_until_closed(settings, team, repo):
    source = branch_archive.resolve(settings, team, ENV)

    assert os.path.dirname(source.git_dir) == _scratch_root(team)
    assert os.path.basename(source.git_dir).startswith("oduflow-archive-")
    assert stat.S_IMODE(os.stat(_scratch_root(team)).st_mode) == 0o700
    source.close()
    assert _scratch_left(team) == []
    assert branch_archive._active == {}


@pytest.mark.parametrize(
    ("cap", "value", "message"),
    [
        ("MAX_SNAPSHOT_BYTES", 10, "larger than"),
        ("MAX_SNAPSHOT_FILES", 1, "more than 1 files"),
        ("SNAPSHOT_DEADLINE_S", -1, "took longer than"),
    ],
)
def test_the_object_copy_is_capped(
    settings, team, repo, monkeypatch, cap, value, message
):
    monkeypatch.setattr(branch_archive, cap, value)

    with pytest.raises(PrerequisiteNotMetError, match=message):
        branch_archive.resolve(settings, team, ENV)
    assert _scratch_left(team) == []
    assert branch_archive._active == {}


def test_a_full_disk_is_reported(settings, team, repo, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(branch_archive, "_snapshot_objects", full)

    with pytest.raises(PrerequisiteNotMetError, match="Not enough disk space"):
        branch_archive.resolve(settings, team, ENV)
    assert _scratch_left(team) == []


def test_a_checkout_changing_mid_copy_is_retried_once(
    settings, team, repo, monkeypatch
):
    real = branch_archive._snapshot_objects
    calls: list[int] = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise FileNotFoundError(2, "vanished mid-copy")
        return real(*args, **kwargs)

    monkeypatch.setattr(branch_archive, "_snapshot_objects", flaky)

    _, archive = _download(settings, team)

    assert len(calls) == 2
    assert any(n.endswith("/notes.txt") for n in archive.namelist())


def test_a_checkout_that_keeps_changing_is_refused(settings, team, repo, monkeypatch):
    def vanished(*args, **kwargs):
        raise FileNotFoundError(2, "vanished mid-copy")

    monkeypatch.setattr(branch_archive, "_snapshot_objects", vanished)

    with pytest.raises(PrerequisiteNotMetError, match="is changing"):
        branch_archive.resolve(settings, team, ENV)
    assert _scratch_left(team) == []
    assert branch_archive._active == {}


def test_a_missing_object_is_refused_before_any_byte(settings, team, repo):
    blob = _git(repo, "rev-parse", "HEAD:notes.txt")
    os.unlink(os.path.join(repo, ".git", "objects", blob[:2], blob[2:]))

    with pytest.raises(PrerequisiteNotMetError, match="missing objects"):
        branch_archive.resolve(settings, team, ENV)
    assert _scratch_left(team) == []


def test_downloads_are_capped_per_team_and_freed_on_close(settings, repo, tmp_path):
    team = settings.teams["1"]
    sources = [
        branch_archive.resolve(settings, team, ENV)
        for _ in range(branch_archive.MAX_DOWNLOADS_PER_TEAM)
    ]
    with pytest.raises(branch_archive.DownloadsBusyError):
        branch_archive.resolve(settings, team, ENV)

    # Another team is not starved by this one.
    other = TeamSettings(team_id="2", data_dir=team.data_dir)
    branch_archive.resolve(settings, other, ENV).close()

    sources[0].close()
    sources[0].close()  # idempotent: frees one slot, not two
    assert not os.path.exists(sources[0].git_dir)
    branch_archive.resolve(settings, team, ENV).close()
    for source in sources[1:]:
        source.close()
    assert branch_archive._active == {}


def test_closing_during_prepare_leaves_nothing_behind(
    settings, team, repo, monkeypatch
):
    entered = threading.Event()
    release = threading.Event()
    real = branch_archive._snapshot_objects

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(branch_archive, "_snapshot_objects", slow)
    source = branch_archive.reserve(team.team_id, ENV)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            branch_archive.prepare(source, settings, team)
        except BaseException as e:
            errors.append(e)

    worker = threading.Thread(target=run)
    worker.start()
    assert entered.wait(10)
    assert _scratch_left(team)  # the copy is under way

    source.close()  # the request was abandoned
    assert branch_archive._active == {}
    release.set()
    worker.join(10)

    assert [type(e) for e in errors] == [PrerequisiteNotMetError]
    assert _scratch_left(team) == []
    assert source.git_dir == ""


def test_a_git_failure_mid_stream_raises_instead_of_ending_quietly(
    settings, team, repo
):
    source = branch_archive.resolve(settings, team, ENV)
    # An object of the private copy goes missing after verification.
    blob = _git(repo, "rev-parse", "HEAD:notes.txt")
    os.unlink(os.path.join(source.git_dir, "objects", blob[:2], blob[2:]))

    with pytest.raises(ExternalCommandError, match="git archive"):
        _collect(source)
    assert not os.path.exists(source.git_dir)
    assert branch_archive._active == {}


def test_stale_scratch_is_swept_at_start(settings, team, tmp_path, monkeypatch):
    system_tmp = tmp_path / "systmp"
    system_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(system_tmp))
    root = tmp_path / "team1" / "archive_tmp"
    root.mkdir(parents=True)
    old = time.time() - branch_archive._STALE_SCRATCH_S - 60
    stale = root / "oduflow-archive-stale"
    (stale / "objects").mkdir(parents=True)
    os.utime(stale, (old, old))
    fresh = root / "oduflow-archive-fresh"
    fresh.mkdir()
    unrelated = root / "something-else"
    unrelated.mkdir()
    os.utime(unrelated, (old, old))
    stale_tmp = system_tmp / "oduflow-archive-old"
    stale_tmp.mkdir()
    os.utime(stale_tmp, (old, old))
    # A team whose data dir has no archive_tmp yet.
    settings.teams["2"] = TeamSettings(team_id="2", data_dir=str(tmp_path / "nope"))

    branch_archive.sweep_stale_scratch(settings)

    assert sorted(os.listdir(root)) == ["oduflow-archive-fresh", "something-else"]
    assert os.listdir(system_tmp) == []


# --- the dashboard endpoint --------------------------------------------------


def _client(settings) -> TestClient:
    app = Starlette()
    mount_web_ui(app, lambda: settings, LockManager())
    return TestClient(app)


def test_endpoint_streams_the_zip_with_download_headers(settings, team, repo):
    head = _git(repo, "rev-parse", "HEAD")

    response = _client(settings).get(f"/api/environments/{ENV}/archive")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == (
        f'attachment; filename="feature-zip-{head[:12]}.zip"'
    )
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert f"feature-zip-{head[:12]}/notes.txt" in archive.namelist()
    assert branch_archive._active == {}
    assert _scratch_left(team) == []


def test_endpoint_frees_the_slot_when_the_client_goes_away(settings, team, repo):
    with open(os.path.join(repo, "big.bin"), "wb") as f:
        f.write(os.urandom(1024 * 1024))
    _git(repo, "add", "big.bin")
    _git(repo, "commit", "-q", "-m", "big")
    source = branch_archive.resolve(settings, team, ENV)
    sent: list[dict] = []

    async def receive() -> dict:
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.body" and len(sent) == 2:
            raise OSError("client went away")
        sent.append(message)

    async def run() -> None:
        await source.start()
        response = branch_archive.ArchiveResponse(source)
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
        await response(scope, receive, send)

    with pytest.raises(Exception):
        asyncio.run(run())

    assert len(sent) == 2  # headers and the first chunk only
    assert not os.path.exists(source.git_dir)
    assert branch_archive._active == {}


def test_endpoint_refusals_are_json(settings, team, repo, _container, monkeypatch):
    client = _client(settings)

    _container["oduflow.local_path"] = "/home/dev/addons"
    response = client.get(f"/api/environments/{ENV}/archive")
    assert response.status_code == 400
    assert "live-mounted" in response.json()["error"]
    del _container["oduflow.local_path"]

    monkeypatch.setitem(
        branch_archive._active, "1", branch_archive.MAX_DOWNLOADS_PER_TEAM
    )
    response = client.get(f"/api/environments/{ENV}/archive")
    assert response.status_code == 429
    assert response.json()["ok"] is False


def test_endpoint_refusals_can_be_plain_text(settings, team, repo, _container):
    client = _client(settings)
    _container["oduflow.local_path"] = "/home/dev/addons"

    response = client.get(f"/api/environments/{ENV}/archive?errors=text")

    assert response.status_code == 400
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert "live-mounted" in response.text
    assert not response.text.lstrip().startswith("{")

    response = client.get("/api/environments/prod-main/archive?errors=text")
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("text/plain")


def test_endpoint_takes_the_slot_before_copying(settings, team, repo, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        branch_archive, "prepare", lambda source, s, t: calls.append(source.env_name)
    )
    monkeypatch.setitem(
        branch_archive._active, "1", branch_archive.MAX_DOWNLOADS_PER_TEAM
    )

    response = _client(settings).get(f"/api/environments/{ENV}/archive")

    assert response.status_code == 429
    assert calls == []


@pytest.mark.parametrize(
    ("site", "status"),
    [
        ("same-site", 403),
        ("cross-site", 403),
        ("same-origin", 200),
        ("none", 200),
        (None, 200),
    ],
)
def test_endpoint_only_serves_dashboard_initiated_downloads(
    settings, team, repo, site, status
):
    headers = {"Sec-Fetch-Site": site} if site else {}

    response = _client(settings).get(
        f"/api/environments/{ENV}/archive", headers=headers
    )

    assert response.status_code == status
    if status == 403:
        assert "from the dashboard" in response.json()["error"]
    assert branch_archive._active == {}


def test_endpoint_reports_a_checkout_that_keeps_changing(
    settings, team, repo, monkeypatch
):
    def vanished(*args, **kwargs):
        raise FileNotFoundError(2, "vanished mid-copy")

    monkeypatch.setattr(branch_archive, "_snapshot_objects", vanished)

    response = _client(settings).get(f"/api/environments/{ENV}/archive")

    assert response.status_code == 400
    # A FlowError mapped to its own status, not a generic 500.
    assert "is changing" in response.json()["error"]
    assert branch_archive._active == {}


def test_endpoint_reports_git_failing_to_start(settings, team, repo, monkeypatch):
    async def cannot_spawn(*args, **kwargs):
        raise OSError(2, "No such file or directory: 'git'")

    monkeypatch.setattr(branch_archive.asyncio, "create_subprocess_exec", cannot_spawn)

    response = _client(settings).get(f"/api/environments/{ENV}/archive")

    assert response.status_code == 500
    assert response.headers["content-type"] == "application/json"
    assert response.json()["ok"] is False
    assert branch_archive._active == {}
    assert _scratch_left(team) == []


def test_endpoint_reports_a_missing_environment(settings, monkeypatch):
    def missing(settings, team, env):
        raise NotFoundError(f"Environment '{env}' does not exist.")

    monkeypatch.setattr(branch_archive, "_environment_labels", missing)

    response = _client(settings).get("/api/environments/gone/archive")

    assert response.status_code == 404
    assert branch_archive._active == {}


def test_endpoint_rejects_production_environments(settings):
    response = _client(settings).get("/api/environments/prod-main/archive")

    assert response.status_code == 400


def test_endpoint_requires_a_dashboard_session(tmp_path, team, repo):
    locked = Settings(
        routing_mode="port",
        base_data_dir=str(tmp_path),
        teams={"1": dataclasses.replace(team, ui_password="s3cret")},
    )

    response = _client(locked).get(f"/api/environments/{ENV}/archive")

    assert response.status_code == 401
