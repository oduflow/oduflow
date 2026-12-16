"""Download ZIP: an environment's branch as a ZIP of its checked-out commit.

The dashboard's More -> Download ZIP streams ``git archive --format=zip`` of
the commit the environment runs (``HEAD`` of the managed checkout at
``<workspace>/repo``). Only committed content is archived: no ``.git``, no
uncommitted or untracked files, no extra-addons repositories.

The checkout is bind-mounted read-write into the Odoo container, so everything
under its ``.git`` must be treated as attacker-writable, and it can change at
any moment while we look at it. Hence:

- git never runs against the checkout. ``git config`` can name programs to
  run (filter drivers, ``core.fsmonitor``), and anything git reads from there
  could be swapped mid-run for a symlink to another checkout on the host, such
  as another team's. The archive is built in a private bare repository of ours
  (fresh config, hooks and attributes; system and global config switched off)
  holding a *copy* of the checkout's objects. git only ever reads that copy.
- The copy is anchored on directory file descriptors: ``repo``, ``.git`` and
  every directory below are opened without following symlinks, and files are
  opened without following symlinks or blocking on FIFOs. Only the names git
  needs are copied (loose objects ``objects/xx/<38 hex>``, ``pack-<sha>.pack``
  and ``.idx``); anything else in the store is ignored, and a whitelisted name
  that is a symlink or special file refuses the download. An object store that
  borrows objects (``info/alternates``) is refused as well.
- The commit id is read from ``HEAD``/refs as files through the same ``.git``
  descriptor, never with ``git rev-parse``. The copy is then checked to hold
  every object of that commit before any byte is sent, so a checkout changed
  mid-copy gives a clean refusal (after one retry), not a truncated ZIP.
- Blobs are read from the object store, never from the working tree, so a
  committed symlink stays a symlink entry in the ZIP and is never followed to
  a file on the host. Secrets that live next to the checkout in the workspace
  (database credentials, ``odoo.conf``, sessions, filestore) are out of reach.

The ZIP itself is streamed straight from git to the client and never stored.
The object copy does live on disk, under ``<team data dir>/archive_tmp`` (so it
counts against the team's disk quota), within size, file-count and time caps;
it is removed when the response ends, and leftovers from a crash are swept at
server start. Each team may run a few downloads at once, so a slow or stuck
client cannot starve other teams.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

import anyio
import anyio.to_thread
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

import docker
from oduflow.docker_ops.client import get_client
from oduflow.errors import (
    BusyError,
    ExternalCommandError,
    NotFoundError,
    PrerequisiteNotMetError,
)
from oduflow.naming import (
    get_repo_path,
    get_resource_name,
    redact_url_credentials,
    slugify_branch,
)
from oduflow.settings import Settings, TeamSettings

logger = logging.getLogger("oduflow")

# Concurrent downloads per team. git archive is CPU-bound (deflate), and a slow
# client keeps its download open for as long as it reads.
MAX_DOWNLOADS_PER_TEAM = 2

# Caps on the object copy a download makes before git archive starts. Bigger
# repositories are better served by git itself.
MAX_SNAPSHOT_BYTES = 2 * 1024**3
MAX_SNAPSHOT_FILES = 200_000
SNAPSHOT_DEADLINE_S = 120

_CHUNK = 64 * 1024
_COPY_CHUNK = 1024 * 1024
_SHA1_RE = re.compile(r"[0-9a-f]{40}")
_LOOSE_DIR_RE = re.compile(r"[0-9a-f]{2}")
_LOOSE_OBJECT_RE = re.compile(r"[0-9a-f]{38}")
_PACK_FILE_RE = re.compile(r"pack-[0-9a-f]{40}\.(?:pack|idx)")
# HEAD and a loose ref are one line; anything longer is not a ref.
_REF_FILE_LIMIT = 4096
# A checkout that keeps changing under the copy gets one more try.
_RETRY_ERRNOS = frozenset({errno.ENOENT, errno.ESTALE, errno.ENOTDIR})
_DISK_FULL_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT})

_SCRATCH_PREFIX = "oduflow-archive-"
# Scratch directories older than this at server start are crash leftovers.
_STALE_SCRATCH_S = 24 * 3600

_slots_lock = threading.Lock()
_active: dict[str, int] = {}


class DownloadsBusyError(BusyError):
    """The team already runs ``MAX_DOWNLOADS_PER_TEAM`` downloads."""


class _IncompleteSnapshot(Exception):
    """The object copy lacks the commit or one of its objects."""


@dataclass
class ArchiveSource:
    """One download: a team slot from ``reserve()``, then (after ``prepare()``)
    the commit to archive and the scratch repository that archives it.

    Holds the slot until closed. ``close()`` may run while ``prepare()`` is
    still copying in a worker thread; ``prepare()`` then cleans up after itself.
    """

    team_id: str
    env_name: str
    commit: str = ""
    # "<env-slug>-<sha12>": the ZIP file name and its top-level directory.
    name: str = ""
    git_dir: str = ""
    _closed: bool = field(default=False, repr=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )
    _proc: asyncio.subprocess.Process | None = field(
        default=None, repr=False, compare=False
    )
    _first_chunk: bytes = field(default=b"", repr=False)

    @property
    def filename(self) -> str:
        return self.name + ".zip"

    @property
    def _stderr_path(self) -> str:
        return os.path.join(self.git_dir, "archive-stderr.log")

    async def start(self) -> None:
        """Start ``git archive`` and wait for its first chunk, so a failure to
        run git is still reported as an error response, not a broken ZIP."""
        with self._lock:
            if self._closed or not self.git_dir:
                raise PrerequisiteNotMetError("The ZIP download was cancelled.")
        try:
            with open(self._stderr_path, "wb") as stderr:
                self._proc = await asyncio.create_subprocess_exec(
                    "git",
                    "--git-dir",
                    self.git_dir,
                    "archive",
                    "--format=zip",
                    f"--prefix={self.name}/",
                    self.commit,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=stderr,
                    env=_git_env(self.git_dir),
                )
        except OSError as e:
            logger.error("Cannot start git archive of '%s': %s", self.env_name, e)
            raise ExternalCommandError("git archive", -1, str(e))
        assert self._proc.stdout is not None
        self._first_chunk = await self._proc.stdout.read(_CHUNK)
        if not self._first_chunk:
            returncode = await self._proc.wait()
            if returncode != 0:
                raise self._failure(returncode)

    async def stream(self) -> AsyncGenerator[bytes, None]:
        """Yield the ZIP as ``git archive`` writes it; ``start()`` first.

        A git failure after the first chunk raises instead of ending quietly, so
        the connection is aborted and the browser reports a failed download
        rather than saving a truncated archive.
        """
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        if self._first_chunk:
            yield self._first_chunk
        while chunk := await proc.stdout.read(_CHUNK):
            yield chunk
        returncode = await proc.wait()
        if returncode != 0:
            raise self._failure(returncode)

    def _failure(self, returncode: int) -> ExternalCommandError:
        try:
            with open(self._stderr_path, "rb") as f:
                output = f.read(_REF_FILE_LIMIT).decode("utf-8", "replace")
        except OSError:
            output = ""
        logger.error(
            "git archive of '%s' at %s failed (exit %s): %s",
            self.env_name,
            self.commit[:12],
            returncode,
            redact_url_credentials(output.strip()),
        )
        return ExternalCommandError(
            "git archive", returncode, redact_url_credentials(output)
        )

    async def aclose(self) -> None:
        """Stop git if it still runs, then ``close()``. Safe on a source that
        was never started or prepared, and when the caller is cancelled."""
        with anyio.CancelScope(shield=True):
            proc = self._proc
            if proc is not None and proc.returncode is None:
                # The client went away mid-download: stop git and reap it.
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            await anyio.to_thread.run_sync(self.close)

    def close(self) -> None:
        """Remove the scratch repository and free the download slot.
        Idempotent and thread-safe."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self.git_dir:
                shutil.rmtree(self.git_dir, ignore_errors=True)
            _release_slot(self.team_id)


def _acquire_slot(team_id: str) -> None:
    with _slots_lock:
        active = _active.get(team_id, 0)
        if active >= MAX_DOWNLOADS_PER_TEAM:
            raise DownloadsBusyError(
                f"{active} ZIP downloads are already running for this team. "
                "Try again when one of them finishes."
            )
        _active[team_id] = active + 1


def _release_slot(team_id: str) -> None:
    with _slots_lock:
        remaining = _active.get(team_id, 0) - 1
        if remaining > 0:
            _active[team_id] = remaining
        else:
            _active.pop(team_id, None)


def _git_env(home: str) -> dict[str, str]:
    """Environment for every git call here: no system or global config (so no
    filter drivers or other programs configured anywhere), nothing inherited
    from the server's own GIT_* variables."""
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": home,
        "XDG_CONFIG_HOME": home,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _environment_labels(
    settings: Settings, team: TeamSettings, env_name: str
) -> dict[str, str]:
    """Labels of the team's environment container; NotFound if it is not theirs."""
    from oduflow.docker_ops.env_ops import _assert_team_owns

    container_name = get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    try:
        container = get_client().containers.get(container_name)
    except docker.errors.NotFound:
        raise NotFoundError(f"Environment '{env_name}' does not exist.")
    _assert_team_owns(container, settings, team, env_name)
    return dict(container.labels or {})


def _tampered(env_name: str, detail: str) -> PrerequisiteNotMetError:
    return PrerequisiteNotMetError(
        f"The git checkout of environment '{env_name}' was modified outside "
        f"Oduflow ({detail}); refusing to archive it. Recreate the environment "
        "to restore a clean checkout."
    )


# --- fd-anchored access to the checkout ---------------------------------------


class _NotRegularFile(OSError):
    """Opened something other than a regular file (FIFO, device, socket)."""


def _open_dir(name: str, dir_fd: int | None) -> int:
    """Open a directory without following a symlink in its place."""
    return os.open(
        name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        dir_fd=dir_fd,
    )


def _open_regular(name: str, dir_fd: int | None) -> int:
    """Open a regular file for reading without following a symlink and without
    blocking on a FIFO planted in its place; OSError otherwise."""
    fd = os.open(
        name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=dir_fd,
    )
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise _NotRegularFile(errno.EINVAL, "not a regular file", name)
    return fd


def _is_symlink(name: str, dir_fd: int) -> bool:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode)


def _exists(name: str, dir_fd: int) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    return True


def _open_git_dir(repo_path: str, env_name: str) -> int:
    """Descriptor of the checkout's ``.git`` directory, opened without
    following a symlink at ``repo`` or ``.git``."""
    missing = NotFoundError(
        f"Environment '{env_name}' has no Oduflow-managed git checkout to download."
    )
    try:
        repo_fd = _open_dir(repo_path, None)
    except OSError as e:
        if e.errno == errno.ELOOP or os.path.islink(repo_path):
            raise _tampered(env_name, "its checkout is redirected by a symlink")
        raise missing
    try:
        return _open_dir(".git", repo_fd)
    except OSError as e:
        # O_DIRECTORY|O_NOFOLLOW reports a symlink as ENOTDIR, like a file.
        if e.errno == errno.ELOOP or _is_symlink(".git", repo_fd):
            raise _tampered(env_name, "its .git is redirected by a symlink")
        raise missing
    finally:
        os.close(repo_fd)


def _read_ref_file(name: str, dir_fd: int) -> str:
    """First line of a small ref file, or "" if it is missing, not a regular
    file, or oversized. A symlink raises, the caller says what was redirected."""
    try:
        fd = _open_regular(name, dir_fd)
    except _NotRegularFile:
        return ""
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise
        return ""
    with os.fdopen(fd, "rb") as f:
        data = f.read(_REF_FILE_LIMIT + 1)
    if len(data) > _REF_FILE_LIMIT:
        return ""
    lines = data.decode("utf-8", "replace").splitlines()
    return lines[0].strip() if lines else ""


def _loose_ref(git_fd: int, parts: list[str], env_name: str) -> str:
    """The loose ref ``refs/a/b/c``, walking each directory by descriptor."""
    redirected = _tampered(env_name, "a ref is redirected by a symlink")
    fds: list[int] = []
    try:
        dir_fd = git_fd
        for part in parts[:-1]:
            try:
                dir_fd = _open_dir(part, dir_fd)
            except OSError as e:
                if e.errno == errno.ELOOP or _is_symlink(part, dir_fd):
                    raise redirected
                return ""
            fds.append(dir_fd)
        try:
            return _read_ref_file(parts[-1], dir_fd)
        except OSError:
            raise redirected
    finally:
        for fd in fds:
            os.close(fd)


def _packed_ref(git_fd: int, ref: str) -> str:
    try:
        fd = _open_regular("packed-refs", git_fd)
    except OSError:
        return ""
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            sha, _, name = line.rstrip("\n").partition(" ")
            if name == ref:
                return sha
    return ""


def _head_commit(git_fd: int, env_name: str) -> str:
    """The commit HEAD points at, read from the ref files under ``git_fd``.

    ``git rev-parse`` would load the checkout's ``.git/config``, which the Odoo
    container can rewrite; reading HEAD, the loose ref and packed-refs directly
    involves no git configuration at all.
    """
    try:
        value = _read_ref_file("HEAD", git_fd)
    except OSError:
        raise _tampered(env_name, "HEAD is redirected by a symlink")
    if value.startswith("ref:"):
        ref = value[4:].strip()
        parts = ref.split("/")
        if parts[0] != "refs" or any(p in ("", ".", "..") for p in parts):
            raise _tampered(env_name, "HEAD points outside refs/")
        value = _loose_ref(git_fd, parts, env_name) or _packed_ref(git_fd, ref)
    if not _SHA1_RE.fullmatch(value):
        raise PrerequisiteNotMetError(
            f"Cannot resolve the checked-out commit of environment '{env_name}'."
        )
    return value


# --- the object copy --------------------------------------------------------


class _Budget:
    """Caps on one object copy: bytes actually copied, files, wall clock."""

    def __init__(self, env_name: str, deadline: float) -> None:
        self.env_name = env_name
        self.deadline = deadline
        self.bytes = 0
        self.files = 0

    def add_file(self) -> None:
        self.files += 1
        if self.files > MAX_SNAPSHOT_FILES:
            raise PrerequisiteNotMetError(
                f"The git object store of '{self.env_name}' has more than "
                f"{MAX_SNAPSHOT_FILES:,} files; download it with git instead."
            )
        self.check_time()

    def add_bytes(self, count: int) -> None:
        self.bytes += count
        if self.bytes > MAX_SNAPSHOT_BYTES:
            raise PrerequisiteNotMetError(
                f"The git object store of '{self.env_name}' is larger than "
                f"{MAX_SNAPSHOT_BYTES / 1024**3:g} GiB; download it with git instead."
            )

    def check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise PrerequisiteNotMetError(
                f"Preparing the ZIP of '{self.env_name}' took longer than "
                f"{SNAPSHOT_DEADLINE_S} seconds; download it with git instead."
            )


def _open_store_dir(name: str, dir_fd: int, env_name: str) -> int:
    """A directory git needs (``objects``, ``pack``, ``xx``): a symlink or
    anything but a directory in its place is tampering."""
    try:
        return _open_dir(name, dir_fd)
    except OSError as e:
        if e.errno in (errno.ENOTDIR, errno.ELOOP) and _exists(name, dir_fd):
            raise _tampered(
                env_name, "the object store holds a symlink or special file"
            )
        raise


def _copy_object_file(
    name: str, src_dir_fd: int, dest_path: str, budget: _Budget, env_name: str
) -> None:
    budget.add_file()
    try:
        src = _open_regular(name, src_dir_fd)
    except OSError as e:
        if isinstance(e, _NotRegularFile) or e.errno == errno.ELOOP:
            raise _tampered(
                env_name, "the object store holds a symlink or special file"
            )
        raise
    try:
        out = os.open(
            dest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600
        )
        try:
            while chunk := os.read(src, _COPY_CHUNK):
                budget.add_bytes(len(chunk))
                view = memoryview(chunk)
                while view:
                    view = view[os.write(out, view) :]
                budget.check_time()
        finally:
            os.close(out)
    finally:
        os.close(src)


def _copy_whitelisted(
    src_fd: int,
    dest_dir: str,
    pattern: re.Pattern[str],
    budget: _Budget,
    env_name: str,
) -> None:
    """Copy the regular files of ``src_fd`` whose names match ``pattern``."""
    os.makedirs(dest_dir, mode=0o700, exist_ok=True)
    with os.scandir(src_fd) as entries:
        for entry in entries:
            if not pattern.fullmatch(entry.name):
                continue
            if not entry.is_file(follow_symlinks=False):
                raise _tampered(
                    env_name, "the object store holds a symlink or special file"
                )
            _copy_object_file(
                entry.name,
                src_fd,
                os.path.join(dest_dir, entry.name),
                budget,
                env_name,
            )


def _snapshot_objects(
    git_fd: int, dest_objects: str, env_name: str, budget: _Budget
) -> None:
    """Copy the checkout's loose objects and packs into ``dest_objects``.

    A whitelist, not a recursive copy: git needs nothing else to archive a
    commit, and everything else in the store (``info/``, commit-graph, pack
    bitmaps, temporary files) is ignored whatever it is.
    """
    objects_fd = _open_store_dir("objects", git_fd, env_name)
    try:
        if _exists("info/alternates", objects_fd):
            raise _tampered(env_name, "the object store borrows objects from elsewhere")
        with os.scandir(objects_fd) as entries:
            names = [e.name for e in entries]
        for name in names:
            if name == "pack":
                pattern = _PACK_FILE_RE
            elif _LOOSE_DIR_RE.fullmatch(name):
                pattern = _LOOSE_OBJECT_RE
            else:
                continue
            sub_fd = _open_store_dir(name, objects_fd, env_name)
            try:
                _copy_whitelisted(
                    sub_fd, os.path.join(dest_objects, name), pattern, budget, env_name
                )
            finally:
                os.close(sub_fd)
            budget.check_time()
    finally:
        os.close(objects_fd)


def _run_git(
    git_dir: str, *args: str, timeout: int = 30, discard_stdout: bool = False
) -> str:
    try:
        result = subprocess.run(
            ["git", "--git-dir", git_dir, *args],
            check=True,
            stdout=subprocess.DEVNULL if discard_stdout else subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            env=_git_env(git_dir),
            stdin=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as e:
        raise ExternalCommandError(
            f"git {args[0]}", e.returncode, redact_url_credentials(e.stderr or "")
        )
    except subprocess.TimeoutExpired:
        raise ExternalCommandError(f"git {args[0]}", -1, f"Timed out ({timeout}s).")
    return (result.stdout or "").strip()


def _verify_snapshot(scratch: str, commit: str) -> None:
    """The copy holds the commit and every tree and blob it references."""
    try:
        kind = _run_git(scratch, "cat-file", "-t", commit)
    except ExternalCommandError:
        kind = ""
    if kind != "commit":
        raise _IncompleteSnapshot(f"commit {commit[:12]} is missing")
    try:
        _run_git(
            scratch,
            "rev-list",
            "--objects",
            "--no-walk",
            commit,
            timeout=60,
            discard_stdout=True,
        )
    except ExternalCommandError as e:
        if e.exit_code == -1:  # timed out: not something a retry fixes
            raise
        raise _IncompleteSnapshot(e.output.strip())


def _init_scratch(scratch: str) -> None:
    _run_git(scratch, "init", "--quiet", "--bare", "--template=", scratch)


def _snapshot_once(repo_path: str, scratch: str, env_name: str, deadline: float) -> str:
    git_fd = _open_git_dir(repo_path, env_name)
    try:
        commit = _head_commit(git_fd, env_name)
        _snapshot_objects(
            git_fd,
            os.path.join(scratch, "objects"),
            env_name,
            _Budget(env_name, deadline),
        )
    finally:
        os.close(git_fd)
    _verify_snapshot(scratch, commit)
    return commit


def _snapshot(repo_path: str, scratch: str, env_name: str) -> str:
    """Copy the checkout's objects into ``scratch`` and return the commit.

    A checkout that changes mid-copy (a pull, a gc, a branch switch) is retried
    once from a clean store with HEAD read afresh. Tampering is never retried.
    """
    deadline = time.monotonic() + SNAPSHOT_DEADLINE_S
    for attempt in (1, 2):
        if attempt > 1:
            shutil.rmtree(os.path.join(scratch, "objects"), ignore_errors=True)
            _init_scratch(scratch)
        try:
            return _snapshot_once(repo_path, scratch, env_name, deadline)
        except (OSError, _IncompleteSnapshot) as e:
            if isinstance(e, OSError) and e.errno not in _RETRY_ERRNOS:
                raise
            logger.warning(
                "ZIP of '%s': object copy attempt %d failed: %s", env_name, attempt, e
            )
    raise PrerequisiteNotMetError(
        f"The git checkout of environment '{env_name}' is changing or has missing "
        "objects; try again in a moment."
    )


def _scratch_root(team: TeamSettings) -> str | None:
    """Where scratch repositories go: the team's data dir (so the copy counts
    against its disk quota), or the system temp dir without one."""
    if not team.data_dir:
        return None
    root = os.path.join(team.data_dir, "archive_tmp")
    os.makedirs(root, mode=0o700, exist_ok=True)
    return root


# --- public API ---------------------------------------------------------------


def reserve(team_id: str, env_name: str) -> ArchiveSource:
    """Take one of the team's download slots (``DownloadsBusyError`` when
    none is free). No I/O; ``close()`` the source to give the slot back."""
    _acquire_slot(team_id)
    return ArchiveSource(team_id=team_id, env_name=env_name)


def prepare(source: ArchiveSource, settings: Settings, team: TeamSettings) -> None:
    """Check that the environment can be downloaded and build its scratch
    repository. Blocking; run it in a worker thread.

    If the source is closed while this runs (the request was abandoned), the
    scratch repository is removed here rather than left behind.
    """
    env_name = source.env_name
    labels = _environment_labels(settings, team, env_name)
    if labels.get("oduflow.local_path"):
        raise PrerequisiteNotMetError(
            f"Environment '{env_name}' is live-mounted from a local directory; "
            "it has no Oduflow-managed branch to download."
        )
    repo_path = get_repo_path(env_name, team.workspaces_dir)
    scratch = ""
    published = False
    try:
        scratch = tempfile.mkdtemp(prefix=_SCRATCH_PREFIX, dir=_scratch_root(team))
        _init_scratch(scratch)
        commit = _snapshot(repo_path, scratch, env_name)
        with source._lock:
            if not source._closed:
                source.commit = commit
                source.name = f"{slugify_branch(env_name)}-{commit[:12]}"
                source.git_dir = scratch
                published = True
    except OSError as e:
        if e.errno in _DISK_FULL_ERRNOS:
            raise PrerequisiteNotMetError(
                f"Not enough disk space or quota to prepare the ZIP of '{env_name}'."
            )
        raise
    finally:
        if scratch and not published:
            shutil.rmtree(scratch, ignore_errors=True)
    if not published:
        raise PrerequisiteNotMetError("The ZIP download was cancelled.")


def resolve(settings: Settings, team: TeamSettings, env_name: str) -> ArchiveSource:
    """``reserve()`` and ``prepare()`` in one call; the caller must ``close()``
    the returned source (``ArchiveResponse`` does) to give the slot back."""
    source = reserve(team.team_id, env_name)
    try:
        prepare(source, settings, team)
    except BaseException:
        source.close()
        raise
    return source


def sweep_stale_scratch(settings: Settings) -> None:
    """Remove scratch repositories a crashed or killed server left behind.
    Best effort: never raises."""
    roots = {tempfile.gettempdir()}
    for team in settings.teams.values():
        if team.data_dir:
            roots.add(os.path.join(team.data_dir, "archive_tmp"))
    cutoff = time.time() - _STALE_SCRATCH_S
    for root in sorted(roots):
        try:
            with os.scandir(root) as entries:
                stale = [
                    entry.path
                    for entry in entries
                    if entry.name.startswith(_SCRATCH_PREFIX)
                    and _is_stale_dir(entry, cutoff)
                ]
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning("Cannot sweep ZIP scratch directories in %s: %s", root, e)
            continue
        for path in stale:
            try:
                shutil.rmtree(path)
            except OSError as e:
                logger.warning("Cannot remove stale ZIP scratch %s: %s", path, e)
            else:
                logger.info("Removed stale ZIP scratch directory %s", path)


def _is_stale_dir(entry: os.DirEntry[str], cutoff: float) -> bool:
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return False
    return (
        stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and st.st_mtime < cutoff
    )


class ArchiveResponse(StreamingResponse):
    """The ZIP download of a started source. However the response ends —
    finished, failed or abandoned by the client — git is stopped and the
    source is closed."""

    def __init__(self, source: ArchiveSource) -> None:
        self._source = source
        self._stream = source.stream()
        super().__init__(
            self._stream,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{source.filename}"',
                # Private source code: keep it out of browser and proxy caches.
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._stream.aclose()
                await self._source.aclose()
