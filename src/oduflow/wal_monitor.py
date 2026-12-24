"""Local WAL progress monitoring and a persistent production disk circuit breaker.

Sampling and protection run independently of backup jobs and HTTP requests.
Emergency shutdown deliberately does not wait for deployment/backup locks:
those operations may themselves be stuck while the disk fills.
"""

from __future__ import annotations

import copy
import fcntl
import json
import logging
import math
import os
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

import docker
from oduflow.errors import BusyError, PrerequisiteNotMetError
from oduflow.locking import LockManager
from oduflow.settings import Settings

logger = logging.getLogger("oduflow")
INTERVAL = 15
STALE_AFTER = 60
GIB = 1024**3
_STATE_SIZE = 16384
_GUARD_KEY = "wal:guard"
_GUARD_WAIT = 60  # seconds to wait for another process's decision
_GUARD_STUCK = 180  # longer than any operator action can take
_DISK_RESERVE = "Production WAL disk reached its safety reserve"
_MANAGED_HBA = "/var/lib/postgresql/data/pg_hba.conf"
_STALLED = "WAL archiving has stopped making progress"
_QUEUE_CRITICAL = "WAL archive queue reached its critical alert threshold"
_UPLOAD_FAILED = "Last WAL upload failed; PostgreSQL will retry"
_PAUSED = "Archiving paused; WAL continues to accumulate"
_UNREADABLE = "WAL guard state unreadable"
_CHANGED_HANDS = (
    "WAL protection changed hands while stopping production; "
    "the next sample decides again"
)
_emergency: set[str] = set()
_monitors: dict[str, Monitor] = {}
_policies: dict[str, dict[str, Any]] = {}
# Restart policies a stop disabled that a release has not given back yet.
_unsettled: dict[str, dict[str, Any]] = {}
# The last guard state the monitor knows to be on disk: read or written by it.
_on_disk: dict[str, dict[str, Any]] = {}
_registry_lock = threading.Lock()


def _path(settings: Settings) -> str:
    return os.path.join(settings.base_data_dir, "wal_guard.json")


@dataclass
class _Basis:
    """A guard state on disk, whether it could be read and whether it exists.

    Compared by content: an in-place write may keep the inode and, on a coarse
    clock, the mtime too. A failed read fails closed, and a latch read once as
    unreadable keeps that reason: only the read itself tells a failure.
    """

    stored: dict[str, Any]
    readable: bool = True
    exists: bool = True

    @classmethod
    def read(cls, settings: Settings) -> _Basis:
        """Without the memory latch of this process."""
        try:
            with open(_path(settings)) as f:
                value = json.load(f)
            if not isinstance(value, dict) or value.get("version") != 1:
                raise ValueError("invalid guard state")
        except FileNotFoundError:
            return cls({"version": 1, "latched": False, "paused": False}, exists=False)
        except (OSError, ValueError):
            return cls({"version": 1, "latched": True, "reason": _UNREADABLE}, False)
        return cls(value)

    @property
    def trusted(self) -> bool:
        """Read from an existing file: neither a failure nor a default."""
        return self.readable and self.exists

    def same_decision(self, other: _Basis) -> bool:
        return (self.readable, self.exists) == (
            other.readable,
            other.exists,
        ) and _same_decision(self.stored, other.stored)

    def guard(self, settings: Settings) -> dict[str, Any]:
        """The latch as state() reads it, with the memory latch."""
        guard = copy.deepcopy(self.stored)
        if settings.base_data_dir in _emergency:
            guard["latched"] = True
        return guard


def _stored(settings: Settings) -> dict[str, Any]:
    return _Basis.read(settings).stored


def state(settings: Settings) -> dict[str, Any]:
    value = _stored(settings)
    if settings.base_data_dir in _emergency:
        value["latched"] = True
    return value


def _released(previous: dict[str, Any] | None, now: _Basis) -> bool:
    """Whether *now* is a release of the latch *previous*, the last state known
    to be on disk: an existing, readable file with that latch lifted.

    A release keeps the incident's `protected_at`; a pause that read the state
    before that latch brings back an older one. A failed read, a missing file
    or a first look proves nothing.
    """
    return (
        previous is not None
        and bool(previous.get("latched"))
        and now.trusted
        and not now.stored.get("latched")
        and now.stored.get("protected_at") == previous.get("protected_at")
    )


def _read_guard(settings: Settings) -> tuple[dict[str, Any], _Basis]:
    """The latch, and the state on disk it comes from.

    A release by another process of the last latch known to be on disk also
    lifts the memory latch and the policies left by a failed write of this one:
    the file is authoritative. A latch whose file vanishes stays, in memory.
    """
    base = settings.base_data_dir
    basis = _Basis.read(settings)
    previous = _on_disk.get(base)
    if _released(previous, basis):
        _emergency.discard(base)
        _policies.pop(base, None)
    guard = basis.guard(settings)
    if previous is not None and previous.get("latched") and not basis.exists:
        # Kept with what restricts a start: the connection fence (an unknown
        # one refuses recovery), the incident and the policies to restore.
        _emergency.add(base)
        guard = {**copy.deepcopy(previous), "latched": True}
        guard.setdefault("hba_file", None)
    if basis.trusted:
        _on_disk[base] = basis.stored
    if not guard.get("latched"):
        # Another process may have released the latch: a later one must not
        # restore the policies remembered for this one.
        _policies.pop(base, None)
    return guard, basis


def _same_decision(one: dict[str, Any], other: dict[str, Any]) -> bool:
    """Equal but for the pause, which `wal pause` and `resume` change alone."""
    return {k: v for k, v in one.items() if k != "paused"} == {
        k: v for k, v in other.items() if k != "paused"
    }


def _guard_locks(settings: Settings) -> LockManager:
    return LockManager(os.path.join(settings.base_data_dir, ".locks"))


class _Conflict(Exception):
    """Another process wrote the guard state while this one was writing it."""


class _Unsynced(OSError):
    """The guard file was replaced, but its directory could not be synced."""


@dataclass(eq=False)
class _Unlocked:
    """A protective stop decided without the guard lock, and what it rests on.

    Stopping takes a while, one container after another. The hung holder may
    die meanwhile, and an operator start a recovery that gets its own time. A
    reached reserve is enforced whoever holds the lock, as in _latch_disk, but
    a newer recovery or release is kept: the stop is checked against the state
    on disk, by content, and against the holder before each write and Docker
    change. A write of another process can still land in the instant between
    such a check and the rename or in-place write that follows it; the next
    check then sees only this write. Without the lock nothing closes that
    window, but its holder rechecks the latch.
    """

    settings: Settings
    holder: int | None  # the mark of the hung holder; None when unknown
    basis: _Basis
    emergency: bool  # the memory latch before this decision
    reserve: bool = False  # a reached reserve, which no holder delays
    # States on disk that leave the decision standing: the one it rests on and
    # every write of this process, which may fail half done.
    accepted: list[dict[str, Any]] = field(default_factory=list)
    saved: dict[str, Any] | None = None  # the last write of this process
    rewrite: bool = False  # the latch on disk lost that write
    newer: _Basis | None = None  # a decision of another process since
    rests_on: dict[str, Any] | None = field(default=None, init=False)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        # A missing file rests on its default state, but releases no latch.
        self.rests_on = self.basis.stored if self.basis.trusted else None
        if self.basis.readable:
            self.accepted.append(self.basis.stored)

    def _same_holder(self) -> bool:
        if self.reserve:
            return True
        mark = _guard_locks(self.settings).holder_mark(_GUARD_KEY)
        return None in (mark, self.holder) or mark == self.holder

    def holds(self, guard: dict[str, Any]) -> bool:
        """Whether the stop still stands; a newer pause is taken into *guard*."""
        with self.lock:
            if self.newer is not None:
                return False
            now = _Basis.read(self.settings)
            if now.trusted:
                stored = now.stored
                if not any(_same_decision(stored, seen) for seen in self.accepted):
                    self.newer = now
                    return False
                guard["paused"] = stored.get("paused", False)
            # Compared with the last write of this process even when the file
            # equals the state this stop rests on again: a pause that read that
            # state may have put it back. Then, or when the write failed or the
            # file vanished, write the latch again.
            self.rewrite = self.saved is not None and (
                not now.trusted or not _same_decision(now.stored, self.saved)
            )
            self.basis = now
            return self._same_holder()

    def released(self) -> bool:
        """The newer decision lifts the latch this stop wrote or rests on."""
        return self.newer is not None and any(
            _released(latch, self.newer) for latch in (self.saved, self.rests_on)
        )

    def unchanged(self) -> bool:
        """Checked right before a write: nobody has written or taken the lock."""
        return _Basis.read(self.settings) == self.basis and self._same_holder()

    def writing(self, guard: dict[str, Any]) -> Callable[[], None]:
        """Accept this write of *guard* once it starts, even if it fails half
        done. Returns the undo for a write that never reached the file."""
        saved, rewrite = self.saved, self.rewrite
        self.saved = json.loads(json.dumps(guard))
        self.accepted.append(self.saved)
        self.rewrite = False

        def undo() -> None:
            self.accepted.pop()
            self.saved, self.rewrite = saved, rewrite

        return undo

    def abandon(self) -> None:
        """Leave the decision to the process that made a newer one.

        A release of this latch also lifts the memory latch and the policies
        remembered since a failed write: the file is authoritative. A newer
        latch or a new holder leaves only the memory latch this decision
        added; once this one has written, a failed write keeps it.
        """
        base = self.settings.base_data_dir
        if self.released():
            _emergency.discard(base)
            _policies.pop(base, None)
        elif (self.newer is not None or self.saved is None) and not self.emergency:
            _emergency.discard(base)
        logger.warning(_CHANGED_HANDS)

    def restore(self, changed: list[Any], policies: dict[str, Any]) -> None:
        """Give back the restart policies this stop took, after a release.

        That release may have restored them before this process disabled them.
        Whatever is not given back now waits in _unsettled for the monitor to
        see the outcome with the lock: a release gets them back, a latch takes
        them over.
        """
        taken = {container.id: policies[container.id] for container in changed}
        if self.released():
            taken = _restore_policies(
                self.settings, taken, {container.id: container for container in changed}
            )
        _unsettled.setdefault(self.settings.base_data_dir, {}).update(taken)


def _restore_policies(
    settings: Settings,
    taken: dict[str, Any],
    containers: dict[str, Any] | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Restore *taken* restart policies while the latch stays released.

    Checked before each update: an existing, readable guard file without the
    latch, and no memory latch. Returns what is left to restore: after a
    failure, or once the latch is back.
    """

    def released() -> bool:
        now = _Basis.read(settings)
        return (
            now.trusted
            and not now.stored.get("latched")
            and settings.base_data_dir not in _emergency
        )

    left = dict(taken)
    for container_id, policy in taken.items():
        if not released():
            break
        try:
            container = (containers or {}).get(container_id)
            if container is None:
                if client is None:
                    continue
                container = client.containers.get(container_id)
            # Docker may take a while: a latch may have come meanwhile.
            if not released():
                break
            container.update(restart_policy=policy)
        except docker.errors.NotFound:
            pass  # gone: nothing to restore
        except Exception:
            logger.exception("Could not restore restart for %s", container_id)
            continue  # tried again on the next sample
        del left[container_id]
    return left


def _settle_policies(client: Any, settings: Settings, basis: _Basis) -> None:
    """With the lock: give back the policies a stop disabled, once released.

    Waits while the guard file is unreadable or missing or the memory latch is
    set; a latch on disk takes them over in enforce_stop.
    """
    base = settings.base_data_dir
    taken = _unsettled.get(base)
    if not taken or not basis.trusted or basis.guard(settings).get("latched"):
        return
    left = _restore_policies(settings, taken, client=client)
    if left:
        _unsettled[base] = left
    else:
        _unsettled.pop(base, None)


@contextmanager
def _guard_lock(settings: Settings, timeout: float) -> Iterator[None]:
    """Serialize decisions on the latch across processes, from reading to acting.

    Without it a monitor acts on a latch it read before `oduflow wal recover` or
    `release` in another process, and stops PostgreSQL or restores the latch.
    Not reentrant, and the kernel releases it when its holder dies.
    """
    locks = _guard_locks(settings)
    if not locks.acquire_env_blocking(_GUARD_KEY, timeout):
        raise BusyError(
            "Another Oduflow process is handling production WAL protection. "
            "Try again later."
        )
    try:
        locks.mark_holder(_GUARD_KEY)
        yield
    finally:
        locks.release_env(_GUARD_KEY)


@contextmanager
def guard_decision(settings: Settings, timeout: float | None = None) -> Iterator[bool]:
    """Protective use of the lock: wait for it, but never give up protection.

    Yields False while another process still holds the lock: it may be in the
    middle of a recovery, so a latch read now must not stop PostgreSQL.
    """
    decided = True
    with ExitStack() as held:
        try:
            held.enter_context(
                _guard_lock(settings, _GUARD_WAIT if timeout is None else timeout)
            )
        except (BusyError, PrerequisiteNotMetError) as exc:
            # Nobody can recover with an unusable lock, only with a busy one.
            decided = not isinstance(exc, BusyError)
            logger.warning("Checking WAL protection without its lock: %s", exc)
        yield decided


def _save(
    settings: Settings,
    value: dict[str, Any],
    *,
    unchanged: Callable[[], bool] | None = None,
) -> None:
    """Reserve space early; retain an in-place fallback when disk is full.

    An interrupted in-place write is unreadable and therefore fails closed on
    the next boot. A memory latch also prevents starts if both writes fail.
    *unchanged* is asked right before the file is replaced or overwritten,
    after the slow fsync: False raises _Conflict and keeps the other write,
    with the file untouched. _Unsynced after the rename or a full in-place
    write leaves this write in place, perhaps not durably: visible, yet a
    failure.
    """
    os.makedirs(settings.base_data_dir, exist_ok=True)
    payload = json.dumps(value, sort_keys=True).encode().ljust(_STATE_SIZE, b" ")
    tmp = ""
    replaced = False
    try:
        try:
            fd, tmp = tempfile.mkstemp(dir=settings.base_data_dir, prefix="wal-guard.")
            with os.fdopen(fd, "wb") as f:
                if os.geteuid() == 0:
                    # A server running as the data directory's owner reads an
                    # inaccessible file as a latch, and stops production.
                    # Root may be refused too, such as in a user namespace or
                    # on root-squashed storage: saving the state matters more.
                    owner = os.stat(settings.base_data_dir)
                    if os.fstat(f.fileno()).st_uid != owner.st_uid:
                        with suppress(OSError):
                            os.fchown(f.fileno(), owner.st_uid, owner.st_gid)
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            if unchanged is not None and not unchanged():
                raise _Conflict
            os.replace(tmp, _path(settings))
            replaced = True
            directory = os.open(settings.base_data_dir, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as exc:
            if replaced:
                # The file holds this write already, perhaps not durably. Never
                # write by path again: another process may have written since.
                raise _Unsynced(*exc.args) from exc
            # Existing fixed-size blocks can be overwritten without allocating
            # a new file on ext4. Never truncate the reservation first.
            with open(_path(settings), "r+b") as f:
                if os.fstat(f.fileno()).st_size < len(payload):
                    raise
                if unchanged is not None and not unchanged():
                    raise _Conflict from None
                f.write(payload)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError as exc:
                    # Written in full and visible, perhaps not durably.
                    raise _Unsynced(*exc.args) from exc
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _set_paused(settings: Settings, paused: bool) -> None:
    """Change only the pause: a monitor that reaches the disk reserve saves the
    latch without waiting for the guard lock, which the caller holds.

    So the state is checked right before the write: a latch written meanwhile
    gets the pause applied, instead of an older state over it.
    """
    for _ in range(5):
        basis = _Basis.read(settings)

        def unchanged(basis: _Basis = basis) -> bool:
            return _Basis.read(settings) == basis

        try:
            _save(
                settings,
                {**basis.guard(settings), "paused": paused},
                unchanged=unchanged,
            )
            return
        except _Conflict:
            continue
    raise BusyError("WAL guard state keeps changing. Try again later.")


def assert_writable(settings: Settings) -> None:
    if state(settings).get("latched"):
        raise PrerequisiteNotMetError(
            "Production disk protection is active. Recover WAL archiving and "
            "release the cluster protection before starting production work."
        )


def _decode(output: Any) -> str:
    return (
        output.decode("utf-8", errors="replace")
        if isinstance(output, bytes)
        else str(output)
    )


class _InvalidSample(PrerequisiteNotMetError):
    """The sampler returned an incomplete or malformed Docker response."""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable
        self.disk_free_bytes: int | None = None

    def reached_reserve(self, settings: Settings) -> bool:
        return (
            self.disk_free_bytes is not None
            and self.disk_free_bytes <= settings.wal_stop_free_gb * GIB
        )


def _sample_time(value: str) -> float:
    timestamp = float(value)
    if not math.isfinite(timestamp):
        raise ValueError
    return timestamp


def _parse_disk(output: str) -> tuple[int, int, str]:
    # df -P emits a header and one complete row. Only a verified row may
    # trigger protection independently of the rest of the response.
    try:
        marker, header, row, tail = output.split("\n", 3)
        if marker != "DISK" or not header.strip():
            raise ValueError
        _, blocks, used, available, capacity, mount = row.rsplit(None, 5)
        total = int(blocks)
        free = int(available)  # df Available excludes root's reserve
        # A negative Available still needs to trip the disk guard.
        if (
            total <= 0
            or free > total
            or not used.isdecimal()
            or not capacity.endswith("%")
            or not capacity[:-1].isdecimal()
            or not mount.startswith("/")
        ):
            raise ValueError
    except ValueError:
        raise _InvalidSample(
            "Invalid WAL sample: missing or malformed DISK section"
        ) from None

    return total, free, tail


def parse_sample(output: str, now: float) -> dict[str, Any]:
    total, free, tail = _parse_disk(output)
    try:
        archive = _parse_archive(tail, now)
    except _InvalidSample as exc:
        exc.disk_free_bytes = free
        raise
    return {
        "sampled_at": now,
        "disk_total_bytes": total,
        "disk_free_bytes": free,
        **archive,
    }


def _parse_archive(output: str, now: float) -> dict[str, Any]:
    headers = ("WAL", "READY", "CURRENT", "LAST", "END")
    remaining = iter(headers)
    sections: dict[str, list[str]] = {}
    current = ""
    for line in output.splitlines():
        if line in headers:
            expected = next(remaining, "end")
            if line != expected:
                raise _InvalidSample(
                    f"Invalid WAL sample: expected {expected}, got {line}"
                )
            current = line
            sections[current] = []
        elif line:
            if not current or current == "END":
                raise _InvalidSample(
                    "Invalid WAL sample: unexpected data outside WAL sections"
                )
            sections[current].append(line)
    if missing := next(remaining, None):
        raise _InvalidSample(f"Incomplete WAL sample: missing {missing}")
    if not output.endswith("END\n"):
        raise _InvalidSample("Incomplete WAL sample: truncated END marker")

    try:
        current = "WAL"
        sizes = {}
        for line in sections[current]:
            name, size = line.split()
            if not size.isdecimal():
                raise ValueError
            sizes[name] = int(size)

        current = "READY"
        ready_bytes = 0
        oldest = now
        for line in sections[current]:
            name, timestamp = line.split()
            ready_bytes += sizes.get(name.removesuffix(".ready"), 0)
            oldest = min(oldest, _sample_time(timestamp))
        result: dict[str, Any] = {
            "wal_bytes": sum(sizes.values()),
            "ready_count": len(sections["READY"]),
            "ready_bytes": ready_bytes,
            "oldest_ready_seconds": now - oldest,
        }

        current = "CURRENT"
        if sections[current]:
            (line,) = sections[current]
            pid, started, segment = line.split()
            started_at = _sample_time(started)
            result["attempt"] = {
                "pid": int(pid),
                "started_at": started_at,
                "segment": segment,
                "seconds": max(0, now - started_at),
            }
        current = "LAST"
        if sections[current]:
            (line,) = sections[current]
            started, finished, code, segment = line.split()
            result["last_attempt"] = {
                "started_at": _sample_time(started),
                "finished_at": _sample_time(finished),
                "exit_code": int(code),
                "segment": segment,
            }
        return result
    except (IndexError, ValueError):
        # Conversion errors can include raw container output in their message.
        raise _InvalidSample(
            f"Invalid WAL sample: malformed {current} section"
        ) from None


def _sample_filesystem(
    client: Any, settings: Settings, pg: Any, script: str
) -> dict[str, Any]:
    if pg.status == "running":
        code, output = pg.exec_run(
            ["timeout", "10s", "sh", "-c", script], user="postgres"
        )
    else:
        # Docker's volume may live on another host/filesystem. Inspect it from
        # the daemon side, read-only, using the same postgres identity.
        try:
            helper = client.containers.run(
                pg.attrs.get("Image") or settings.postgres_image,
                entrypoint=["timeout", "10s", "sh", "-c", script],
                detach=True,
                network_disabled=True,
                user="postgres",
                volumes={
                    settings.prod_db_volume: {
                        "bind": "/var/lib/postgresql/data",
                        "mode": "ro",
                    }
                },
            )
        except docker.errors.NotFound as exc:
            # A missing image. Callers read NotFound as a missing cluster.
            raise PrerequisiteNotMetError(
                "Cannot inspect production WAL filesystem: image not found"
            ) from exc
        try:
            code = helper.wait(timeout=15).get("StatusCode")
            output = helper.logs()
        finally:
            helper.remove(force=True, v=True)
    text = _decode(output)
    if code != 0:
        error = _InvalidSample(
            "Incomplete WAL sample: missing Docker exit code"
            if code is None
            else f"Cannot inspect production WAL filesystem (exit {code})",
            retryable=code is None,
        )
        # With set -e the WAL header confirms df completed successfully even
        # when the subsequent scan timed out or Docker lost the exit status.
        with suppress(_InvalidSample):
            _, free, tail = _parse_disk(text)
            if tail.startswith("WAL\n"):
                error.disk_free_bytes = free
        raise error
    return parse_sample(text, time.time())


def sample_local(client: Any, settings: Settings) -> dict[str, Any]:
    """Inspect the actual WAL filesystem, including when PostgreSQL is stopped."""
    pg = client.containers.get(settings.prod_db_container)
    script = (Path(__file__).parent / "templates" / "wal-sample.sh").read_text()
    # Older processes re-read the shared template after an in-place upgrade
    # and would misinterpret END as the contents of an empty LAST section.
    script += "\nprintf 'END\\n'\n"
    try:
        result = _sample_filesystem(client, settings, pg, script)
    except _InvalidSample as exc:
        if not exc.retryable or exc.reached_reserve(settings):
            raise  # Never delay a confirmed disk emergency for another Docker call.
        logger.warning("%s. Retrying WAL sampling once (pg_status=%s)", exc, pg.status)
        result = _sample_filesystem(client, settings, pg, script)
    result["pg_status"] = pg.status
    result["restart_count"] = pg.attrs.get("RestartCount", 0)
    if pg.status == "running":
        query = """SELECT json_build_object(
          'archived_count', archived_count, 'last_archived_wal', last_archived_wal,
          'last_archived_time', last_archived_time, 'failed_count', failed_count,
          'last_failed_wal', last_failed_wal, 'last_failed_time', last_failed_time,
          'stats_reset', stats_reset, 'archive_mode', current_setting('archive_mode'),
          'archive_command', current_setting('archive_command'),
          'hba_file', current_setting('hba_file')) FROM pg_stat_archiver"""
        try:
            code, output = pg.exec_run(
                [
                    "timeout",
                    "5s",
                    "psql",
                    "-U",
                    settings.db_user,
                    "-d",
                    "postgres",
                    "-Atc",
                    query,
                ],
                user="postgres",
            )
        except Exception:
            code, output = 1, b""
        if code == 0:
            try:
                result["archiver"] = json.loads(_decode(output))
            except ValueError:
                result["archiver_error"] = "Invalid PostgreSQL archiver statistics"
        else:
            result["archiver_error"] = "PostgreSQL archiver statistics unavailable"
    return result


def assess(
    settings: Settings,
    sample: dict[str, Any],
    previous: dict[str, Any] | None,
    history: list[dict[str, Any]],
    guard: dict[str, Any],
) -> dict[str, Any]:
    """Derive progress/risk without contacting Docker or S3."""
    now = sample["sampled_at"]
    free = sample["disk_free_bytes"]
    reserve = settings.wal_stop_free_gb * GIB
    rate = 0.0
    if history and now - history[0]["sampled_at"] >= 30:
        rate = max(
            0.0,
            (history[0]["disk_free_bytes"] - free) / (now - history[0]["sampled_at"]),
        )
    recent_rate = 0.0
    if history and now - history[-1]["sampled_at"] >= 5:
        # A sudden burst must not be hidden by an earlier cleanup or a flat
        # five-minute average. Use the more conservative observed slope.
        recent_rate = max(
            0.0,
            (history[-1]["disk_free_bytes"] - free) / (now - history[-1]["sampled_at"]),
        )
        rate = max(rate, recent_rate)
    until_reserve = max(0, (free - reserve) / rate) if rate else None
    # df covers the whole filesystem, so an unrelated burst (filestore copy,
    # image pull) can project a breach that never happens. Two guards keep
    # that burst from latching the cluster-wide breaker: only the current
    # slope may project (the five-minute average keeps projecting long after
    # a burst has finished), and the projection must hold across two
    # consecutive samples. Actually reaching the reserve still latches now.
    until_recent = max(0, (free - reserve) / recent_rate) if recent_rate else None
    projected_breach = (
        until_recent is not None and until_recent <= settings.wal_stop_within
    )
    critical_disk = free <= reserve or (
        projected_breach and bool((previous or {}).get("projected_breach"))
    )
    critical_queue = sample["ready_bytes"] >= settings.wal_critical_queue_gb * GIB
    archiver = sample.get("archiver", {})
    old_archiver = (previous or {}).get("archiver", {})
    progressed = bool(previous) and (
        (
            archiver.get("last_archived_time") is not None
            and archiver.get("last_archived_time")
            != old_archiver.get("last_archived_time")
        )
        or (
            archiver.get("stats_reset") == old_archiver.get("stats_reset")
            and archiver.get("archived_count", 0)
            > old_archiver.get("archived_count", 0)
        )
    )
    last_progress = (
        now if progressed or not previous else previous.get("last_progress_at", now)
    )
    if not sample["ready_count"]:
        last_progress = now
    stalled_for = min(max(0, now - last_progress), sample["oldest_ready_seconds"])
    status, detail = (
        "ok",
        "Archiving is idle" if not sample["ready_count"] else "Archiving WAL",
    )
    if settings.backup is None:
        status, detail = "off", "WAL archiving is not configured"
    elif guard.get("paused"):
        status, detail = "warn", _PAUSED
    elif sample.get("pg_status") != "running" or sample.get("archiver_error"):
        status, detail = "error", "PostgreSQL archiver unavailable"
    elif archiver.get("archive_mode") not in {
        "on",
        "always",
    } or "wal-archive.sh" not in archiver.get("archive_command", ""):
        status, detail = "error", "Managed WAL archive command is not active"
    elif sample["ready_count"]:
        # The age and size of the queue are symptoms: they raise the severity,
        # but must not hide a cause that is already known.
        if stalled_for >= settings.wal_stall_after:
            status, detail = "error", _STALLED
        elif (
            stalled_for >= settings.wal_warn_after
            or sample["oldest_ready_seconds"] >= settings.wal_stall_after
        ):
            status, detail = "warn", "WAL archive backlog needs attention"
        if sample.get("last_attempt", {}).get("exit_code"):
            status = "error" if status == "error" else "warn"
            detail = _UPLOAD_FAILED
    if status in {"ok", "warn", "off"}:
        queue_detail = ""
        if critical_queue:
            status = "error"
            queue_detail = _QUEUE_CRITICAL
        elif sample["ready_bytes"] >= settings.wal_warn_queue_gb * GIB:
            status = "warn"
            queue_detail = "WAL archive queue exceeded its warning size"
        if queue_detail and detail not in {_PAUSED, _UPLOAD_FAILED}:
            detail = queue_detail
    archive_status, archive_detail = status, detail
    if free / max(1, sample["disk_total_bytes"]) < 0.15 and status in {"ok", "off"}:
        status, detail = "warn", "Production WAL filesystem has less than 15% available"
    if critical_disk:
        status, detail = "error", _DISK_RESERVE
    if guard.get("latched"):
        status, detail = (
            "error",
            guard.get("reason") or "Production disk protection is active",
        )
    return {
        **sample,
        "status": status,
        "detail": detail,
        "archive_status": archive_status,
        "archive_detail": archive_detail,
        "last_progress_at": last_progress,
        "no_progress_seconds": stalled_for,
        "disk_growth_bytes_per_second": round(rate, 1),
        "seconds_to_reserve": until_reserve,
        "projected_breach": projected_breach,
        "disk_status": "error"
        if critical_disk or guard.get("latched")
        else ("warn" if free / max(1, sample["disk_total_bytes"]) < 0.15 else "ok"),
        "critical_disk": critical_disk,
        "critical_queue": critical_queue,
        "warn_queue_bytes": settings.wal_warn_queue_gb * GIB,
        "critical_queue_bytes": settings.wal_critical_queue_gb * GIB,
        "reserve_bytes": reserve,
        "resume_bytes": settings.wal_resume_free_gb * GIB,
    }


def cancel_attempt(client: Any, settings: Settings) -> None:
    """Signal only wal-push, including legacy attempts predating the wrapper."""
    script = r"""
for proc in /proc/[0-9]*; do
    test -r "$proc/cmdline" || continue
    cmd=$(tr '\000' ' ' < "$proc/cmdline" 2>/dev/null) || continue
    case "$cmd" in
      '/opt/oduflow-bin/wal-g --config /etc/walg/walg.json wal-push '*)
        started=$(awk '{print $22}' "$proc/stat" 2>/dev/null) || continue
        kill -TERM "${proc##*/}" 2>/dev/null || true
        sleep 1
        current=$(awk '{print $22}' "$proc/stat" 2>/dev/null) || continue
        # PID reuse must never turn retry-upload into killing another process.
        if test "$started" = "$current"; then
            kill -KILL "${proc##*/}" 2>/dev/null || true
        fi ;;
    esac
done
"""
    pg = client.containers.get(settings.prod_db_container)
    code, _ = pg.exec_run(["timeout", "5s", "sh", "-c", script], user="postgres")
    if code:
        raise PrerequisiteNotMetError("Could not interrupt the current WAL upload")


def _stop_container(container: Any) -> str | None:
    try:
        if container.status == "paused":
            container.unpause()
        if container.status in {"running", "restarting", "paused"}:
            container.stop(timeout=30)
        return None
    except Exception:
        logger.exception("WAL protection could not stop %s", container.name)
        return str(container.name)


def recovery_fence(client: Any, settings: Settings, *, enabled: bool) -> None:
    """Offline HBA fence: recovery admits local maintenance, never app writers.

    Keep networking intact so private S3 endpoints still work. The original
    HBA is retained in PGDATA and survives both Docker and Oduflow restarts.
    """
    common = "set -eu; cd /var/lib/postgresql/data; original=.oduflow-wal-pg_hba.conf; "
    if enabled:
        script = common + (
            'test -e "$original" || cp -p pg_hba.conf "$original"; '
            "printf 'local all all trust\\nhost all all 0.0.0.0/0 reject\\nhost all all ::/0 reject\\n' > pg_hba.conf.wal-tmp; "
            "chmod 600 pg_hba.conf.wal-tmp; mv pg_hba.conf.wal-tmp pg_hba.conf"
        )
        pg = client.containers.get(settings.prod_db_container)
        helper = client.containers.run(
            pg.attrs.get("Image") or settings.postgres_image,
            entrypoint=["timeout", "10s", "sh", "-c", script],
            detach=True,
            network_disabled=True,
            user="postgres",
            volumes={
                settings.prod_db_volume: {
                    "bind": "/var/lib/postgresql/data",
                    "mode": "rw",
                }
            },
        )
        try:
            code = helper.wait(timeout=15)["StatusCode"]
        finally:
            helper.remove(force=True, v=True)
    else:
        script = (
            common
            + 'cp -p "$original" pg_hba.conf.wal-tmp; mv pg_hba.conf.wal-tmp pg_hba.conf'
        )
        pg = client.containers.get(settings.prod_db_container)
        code, _ = pg.exec_run(["timeout", "5s", "sh", "-c", script], user="postgres")
        if not code:
            code, _ = pg.exec_run(
                [
                    "timeout",
                    "5s",
                    "psql",
                    "-U",
                    settings.db_user,
                    "-d",
                    "postgres",
                    "-Atc",
                    "SELECT pg_reload_conf()",
                ],
                user="postgres",
            )
        if not code:
            code, _ = pg.exec_run(
                ["rm", "-f", "/var/lib/postgresql/data/.oduflow-wal-pg_hba.conf"],
                user="postgres",
            )
    if code:
        raise PrerequisiteNotMetError(
            "Could not update the production recovery connection fence"
        )


def _persist(
    settings: Settings, guard: dict[str, Any], unlocked: _Unlocked | None
) -> bool:
    """Write the latch; False when another process has decided since."""
    for _ in range(3):
        undo = None if unlocked is None else unlocked.writing(guard)
        try:
            _save(
                settings,
                guard,
                unchanged=None if unlocked is None else unlocked.unchanged,
            )
        except _Conflict:
            assert unlocked is not None and undo is not None
            undo()  # nothing reached the file
            if not unlocked.holds(guard):
                return False
            continue  # a pause, say: write again with it
        except OSError as exc:
            # Half written, or not durable after the rename: the memory latch
            # stays, and the next check still tells this write from others.
            # A rename that happened is on disk all the same: a later release
            # of this latch must be seen as one.
            if isinstance(exc, _Unsynced):
                # Only this full write, as read back: not a half one, nor what
                # another process wrote since.
                written, now = json.loads(json.dumps(guard)), _Basis.read(settings)
                if now.trusted and now.stored == written:
                    _on_disk[settings.base_data_dir] = written
            logger.exception(
                "Could not persist WAL protection; disabling Docker restarts"
            )
        else:
            _on_disk[settings.base_data_dir] = json.loads(json.dumps(guard))
            # The file is authoritative now. Keeping the memory latch would
            # override a release made by another process (`oduflow wal release`).
            if guard.get("latched"):
                _emergency.discard(settings.base_data_dir)
            return True
        break
    else:
        logger.warning("WAL guard state keeps changing; disabling Docker restarts")
    _emergency.add(settings.base_data_dir)
    return True


def enforce_stop(
    client: Any,
    settings: Settings,
    guard: dict[str, Any],
    unlocked: _Unlocked | None = None,
) -> None:
    """Stop production; *unlocked* when decided without the guard lock."""
    containers = client.containers.list(
        all=True,
        filters={"label": [f"{settings.managed_label}=true", "oduflow.prod=true"]},
    )
    # The configured PG container is authoritative even if an old container
    # predates our production labels.
    try:
        pg = client.containers.get(settings.prod_db_container)
        if all(container.id != pg.id for container in containers):
            containers.append(pg)
    except docker.errors.NotFound:
        pass
    if unlocked is not None and not unlocked.holds(guard):
        unlocked.abandon()
        return
    policies = guard.setdefault("restart_policies", {})
    # A _save that failed on a full disk leaves the guard file without the
    # policies we already disabled, so recover them from this process first.
    remembered = _policies.setdefault(settings.base_data_dir, {})
    for container_id, policy in remembered.items():
        policies.setdefault(container_id, policy)
    if unlocked is None:
        # With the lock this latch takes over the policies an earlier stop
        # disabled and no release gave back: its own release restores them.
        for container_id, policy in _unsettled.pop(settings.base_data_dir, {}).items():
            policies.setdefault(container_id, policy)
    for container in containers:
        if container.id in policies:
            continue  # recorded, also by another process: its decision stands
        known = _unsettled.get(settings.base_data_dir, {}).get(container.id)
        if known is not None:
            # Disabled by an earlier stop of this process and not given back:
            # what Docker shows now is that stop's own "no".
            policies[container.id] = known
            continue
        observed = container.attrs.get("HostConfig", {}).get("RestartPolicy") or {}
        if observed.get("Name") in {"", "no"}:
            # Either a previous pass already disabled restarts or the policy is
            # unreadable. Every managed production container is created with
            # unless-stopped, so recording "no" here would make release strip
            # the restart policy permanently.
            observed = {"Name": "unless-stopped"}
        policies[container.id] = observed
    remembered.update(policies)
    if not _persist(settings, guard, unlocked):
        assert unlocked is not None
        unlocked.abandon()
        return

    def stands() -> bool:
        # Applications stop for minutes. A recovery started meanwhile may
        # already have started PostgreSQL, a release restored the policies.
        return unlocked is None or unlocked.holds(guard)

    changed = []
    for container in containers:
        if not stands():
            break
        try:
            container.update(restart_policy={"Name": "no"})
            changed.append(container)
        except Exception:
            logger.exception("Could not disable restart for %s", container.name)
    apps = [c for c in containers if c.name != settings.prod_db_container]

    def stop_app(container: Any) -> str | None:
        return _stop_container(container) if stands() else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        errors = [error for error in pool.map(stop_app, apps) if error]
    if unlocked is not None and not unlocked.holds(guard):
        unlocked.abandon()
        unlocked.restore(changed, policies)
    elif not guard.get("recovering"):
        if (
            unlocked is not None
            and unlocked.rewrite
            and not (_persist(settings, guard, unlocked) and unlocked.holds(guard))
        ):
            # A recovery may have come during this write too, even at the
            # reserve: nothing guards it but this check.
            unlocked.abandon()
            unlocked.restore(changed, policies)
        else:
            for pg in containers:
                if pg.name == settings.prod_db_container:
                    error = _stop_container(pg)
                    if error:
                        errors.append(error)
    if errors:
        raise PrerequisiteNotMetError(
            "Protection could not stop all production containers; will retry"
        )


def _load_incident(path: Path, now: float) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
        if isinstance(value, dict) and all(
            isinstance(value.get(key), (int, float))
            for key in ("opened_at", "logged_at", "level")
        ):
            return value
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    # The file exists only while an incident is open. Keep an unreadable one
    # open from now on, so it is logged, rewritten and eventually closed.
    return {"opened_at": now, "logged_at": 0, "level": logging.NOTSET}


def _save_incident(path: Path, record: dict[str, Any]) -> None:
    # All incident writers hold the same lock through the rename.
    pending = path.with_suffix(".tmp")
    with pending.open("w") as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(pending, path)


def _archive_incident(
    settings: Settings, sample: dict[str, Any], now: float, unsaved: dict[str, Any]
) -> bool:
    """Persist alert state independently of the safety latch, shared across servers.

    ``unsaved`` is the caller's memory of an incident that could not be written,
    so that a full or read-only disk does not repeat the alert on every sample.

    Returns True when the caller must generate a WAL segment: an idle cluster
    produces none, so nothing else would ever confirm that uploads work again.
    """
    path = Path(settings.base_data_dir) / "wal_incident.json"
    status = sample["archive_status"]
    level = logging.ERROR if status == "error" else logging.WARNING
    event = "wal_archive_degraded"
    detail = sample["archive_detail"]
    attempt = sample.get("last_attempt", {})
    log = need_segment = False
    try:
        with ExitStack() as locked:
            owner = True
            try:
                # Never wait for another server: this runs in the thread that
                # protects the disk. Whoever holds the lock does the logging.
                lock = locked.enter_context(path.with_suffix(".lock").open("a"))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                owner = False
            except OSError:
                # Nothing can be shared, such as on a read-only disk. Alert
                # anyway; saving the incident below reports the same error.
                pass
            incident = dict(unsaved) or _load_incident(path, now)
            # After the clock was set back, log at once and wait for uploads
            # from now on. Servers sample at slightly different times.
            if incident and incident["logged_at"] > now + STALE_AFTER:
                incident["logged_at"] = 0
                incident["opened_at"] = min(incident["opened_at"], now)
            if incident.get("segment_requested_at", 0) > now + STALE_AFTER:
                incident["segment_requested_at"] = 0
            if status == "ok":
                if not incident:
                    return False
                # Wrapper timestamps have one-second precision. A different
                # successful attempt in the opening second is valid evidence too.
                confirmed = (
                    attempt.get("exit_code") == 0
                    and attempt.get("finished_at", 0) >= int(incident["opened_at"])
                    and attempt != incident.get("opening_attempt")
                )
                storage_ok = sample.get("storage", {}).get("status") == "ok"
                if storage_ok and confirmed:
                    event = "wal_archive_recovered"
                    level = logging.INFO
                else:
                    detail = "Awaiting confirmed WAL upload"
                    # An overall error here means disk protection: add no WAL.
                    need_segment = (
                        owner
                        and storage_ok
                        and sample["status"] != "error"
                        and not sample["ready_count"]
                        and now - incident.get("segment_requested_at", 0) >= 300
                    )
                    sample.update(archive_status="warn", archive_detail=detail)
                    if sample["status"] == "ok":
                        sample.update(status="warn", detail=detail)
            if not owner:
                return False
            if event == "wal_archive_recovered":
                # Announce it only once closed, or every sample would repeat it.
                path.unlink(missing_ok=True)
                unsaved.clear()
                log = True
                return False
            log = (
                not incident
                or now - incident["logged_at"] >= 300
                or level > incident["level"]
            )
            if log or need_segment:
                record = {
                    "opened_at": now,
                    "opening_attempt": attempt,
                    **incident,
                }
                if log:
                    record.update(logged_at=now, level=level)
                if need_segment:
                    record["segment_requested_at"] = now
                unsaved.update(record)
                _save_incident(path, record)
                unsaved.clear()
        return need_segment
    finally:
        # After releasing the lock, because stderr can block; and even when
        # the record could not be written, such as on a full disk.
        if log:
            logger.log(
                level,
                "event=%s cluster=%s ready_count=%s ready_bytes=%s oldest_ready_seconds=%.0f disk_free_bytes=%s detail=%s",
                event,
                settings.prod_db_container,
                sample.get("ready_count", "unknown"),
                sample.get("ready_bytes", "unknown"),
                sample.get("oldest_ready_seconds", 0),
                sample.get("disk_free_bytes", "unknown"),
                detail,
            )


def _pg_status(settings: Settings, client: Any) -> str:
    try:
        return str(client.containers.get(settings.prod_db_container).status)
    except Exception:
        return "unknown"


def _latch_disk(
    settings: Settings,
    guard: dict[str, Any],
    may_decide: bool,
    *,
    reached_reserve: bool,
    hba_file: str | None,
    basis: _Basis | None = None,
) -> tuple[dict[str, Any], bool]:
    # Only an observed breach can bypass a busy lock. Re-read the latch
    # before doing so: a recovery may have started while sampling. *basis*,
    # read just now, saves the reading again.
    if not may_decide and reached_reserve and not guard.get("latched"):
        guard = state(settings) if basis is None else basis.guard(settings)
        may_decide = not guard.get("latched")
    if may_decide:
        if not guard.get("latched"):
            guard["protected_at"] = time.time()
            guard.pop("recovery_started_at", None)
            # A prior release may have left another cluster's path behind.
            # None explicitly blocks automatic recovery if the path is unknown.
            guard["hba_file"] = hba_file
        guard.update(
            latched=True, recovering=False, reason=guard.get("reason") or _DISK_RESERVE
        )
        guard.setdefault("protected_at", time.time())
        _emergency.add(settings.base_data_dir)
    return guard, may_decide


class Monitor:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.latest: dict[str, Any] = {}
        self.history: deque[dict[str, Any]] = deque(maxlen=20)
        self.thread: threading.Thread | None = None
        self.unsaved_incident: dict[str, Any] = {}
        self.guard_busy_since: float | None = None
        self.guard_holder: int | None = None
        self.reported: dict[str, float] = {}

    def _may_report(self, problem: str) -> bool:
        """Limit a repeating problem like the alerts: the disk may be full."""
        now = time.monotonic()
        if now - self.reported.get(problem, float("-inf")) < 300:
            return False
        self.reported[problem] = now
        return True

    def _enter_guard(self, settings: Settings, held: ExitStack) -> bool:
        """Take the guard lock. False while another process may be deciding.

        A hung process or an unwritable disk must not switch protection off.
        Each holder gets its own time, or the first operator action after a hung
        one would be stopped at once. An unknown holder counts as the same one.
        """
        try:
            held.enter_context(_guard_lock(settings, 0))
            self.guard_busy_since = None
            return True
        except BusyError as exc:
            now = time.monotonic()
            holder = _guard_locks(settings).holder_mark(_GUARD_KEY)
            changed = None not in (holder, self.guard_holder)
            if self.guard_busy_since is None or (
                changed and holder != self.guard_holder
            ):
                self.guard_busy_since = now
                self.guard_holder = holder
            elif self.guard_holder is None:
                # The first known mark: the time of this holder already runs.
                self.guard_holder = holder
            if now - self.guard_busy_since < _GUARD_STUCK:
                return False
            problem: Exception = exc
        except PrerequisiteNotMetError as exc:
            # Nobody can recover with an unusable lock, and a later busy one
            # has a new holder: forget the time and mark of the last one.
            self.guard_busy_since = None
            self.guard_holder = None
            problem = exc
        if self._may_report("guard lock"):
            logger.warning("Checking WAL protection without its lock: %s", problem)
        return True

    def _unlocked(
        self,
        settings: Settings,
        basis: _Basis,
        emergency: bool,
        *,
        local_only: bool,
        decided: bool,
        reserve: bool,
    ) -> _Unlocked | None:
        """What a stop rests on without the guard lock; None while holding it.

        *decided*: before _latch_disk, which bypasses a busy lock only for a
        reached *reserve*.
        """
        if decided and (local_only or self.guard_busy_since is None):
            return None  # held, or unusable: then nobody can recover
        return _Unlocked(
            settings,
            self.guard_holder,
            basis,
            emergency,
            reserve=reserve or not decided,
        )

    def _publish(self, settings: Settings) -> None:
        """Share diagnostics only; the safety latch is persisted separately."""
        from oduflow import walg

        try:
            # Multiple stdio servers can share the directory. Give each writer
            # a private temp file so a reader always opens one complete sample.
            with tempfile.NamedTemporaryFile(
                mode="w", dir=settings.base_data_dir, prefix="wal-status.", delete=False
            ) as tmp:
                try:
                    json.dump(
                        {**self.latest, "preflight": walg.readiness_status(settings)},
                        tmp,
                    )
                    tmp.flush()
                    os.replace(
                        tmp.name, Path(settings.base_data_dir) / "wal_status.json"
                    )
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        except OSError:
            # A full disk must not interfere with protection or mask its errors.
            logger.warning("Could not publish the WAL status sample", exc_info=True)

    def refresh_pg_status(self, settings: Settings, client: Any) -> None:
        """Show what a stop or start just did, without waiting for a sample."""
        if not self.latest:
            return
        self.latest = {**self.latest, "pg_status": _pg_status(settings, client)}

    def _record_incident(
        self, settings: Settings, client: Any, sampled_at: float | None
    ) -> None:
        if settings.backup is None or "archive_status" not in self.latest:
            return
        try:
            # A failed sample keeps the previous sampled_at: use the wall clock.
            now = time.time() if sampled_at is None else sampled_at
            need_segment = _archive_incident(
                settings, self.latest, now, self.unsaved_incident
            )
        except Exception:
            # Runs while another error may be propagating; never replace it.
            if self._may_report("incident"):
                logger.exception("Could not record WAL archive incident")
            return
        if need_segment:
            from oduflow import walg

            try:
                walg.generate_segment(client, settings)
            except Exception:
                logger.exception("Could not generate a WAL segment; will retry")

    def tick(
        self, settings: Settings, client: Any, *, local_only: bool = False
    ) -> None:
        with self.lock, ExitStack() as finished, ExitStack() as guarded:
            # While another process decides, keep sampling, but leave the latch
            # it may be changing alone.
            if local_only:
                # This blocks the monitor thread too: wait for one sample at most.
                may_decide = guarded.enter_context(guard_decision(settings, INTERVAL))
            else:
                may_decide = self._enter_guard(settings, guarded)
            sampled_at: float | None = None
            # Publish errors and not-provisioned results too, not just success.
            # Callbacks run in reverse: the incident first, then publication.
            if not local_only:
                finished.callback(self._publish, settings)
                finished.callback(
                    lambda: self._record_incident(settings, client, sampled_at)
                )
            guard, basis = _read_guard(settings)
            emergency = settings.base_data_dir in _emergency
            if may_decide and (local_only or self.guard_busy_since is None):
                _settle_policies(client, settings, basis)
            if may_decide and not os.path.exists(_path(settings)):
                try:
                    # Without the lock another process may create it meanwhile.
                    _save(
                        settings,
                        guard,
                        unchanged=lambda: not os.path.exists(_path(settings)),
                    )
                except _Conflict:
                    pass
                except OSError:
                    logger.exception(
                        "Could not reserve WAL guard state; still checking disk safety"
                    )
                # Its own reservation is no newer decision: decide and compare
                # from the file as it is now, or as another process created it.
                guard, basis = _read_guard(settings)
                emergency = settings.base_data_dir in _emergency
            stuck = may_decide and not local_only and self.guard_busy_since is not None
            failure: Exception | None = None
            try:
                sample = sample_local(client, settings)
            except Exception as exc:
                failure = exc
            carried = False
            if stuck:
                # Acting without the lock of a hung process. Sampling takes
                # seconds: it may have died since, and an operator may have
                # started a recovery that must not be undone.
                before = basis
                may_decide = self._enter_guard(settings, guarded)
                guard, basis = _read_guard(settings)
                emergency = settings.base_data_dir in _emergency
                if may_decide and self.guard_busy_since is None:
                    _settle_policies(client, settings, basis)
                if basis.same_decision(before):
                    # Only the holder or the pause changed. The new holder may
                    # hang as well: a reached reserve does not wait for it.
                    carried = not may_decide
                else:
                    # A recovery or release meanwhile: the disk may have been
                    # freed or filled since this sample.
                    try:
                        sample, failure = sample_local(client, settings), None
                    except Exception as exc:
                        failure = exc
            try:
                if failure is not None:
                    raise failure
            except docker.errors.NotFound:
                self.latest = {
                    "status": "off",
                    "disk_status": "off",
                    "detail": "Production PostgreSQL not provisioned",
                    "sampled_at": time.time(),
                }
                return
            except Exception as exc:
                # Readers copy the published dict without a lock: complete it first.
                stale = {
                    **self.latest,
                    "status": "error",
                    "detail": "WAL sampling failed; data may be stale",
                }
                # Without a cluster nothing is at risk, and an incident opened
                # for one would never see the upload that closes it. The same
                # holds before the first successful sample. But it may have been
                # created since.
                invalid = exc if isinstance(exc, _InvalidSample) else None
                reserve = invalid is not None and invalid.reached_reserve(settings)
                may_decide = may_decide or (carried and reserve)
                decided = may_decide
                if invalid is not None and reserve:
                    if not decided:  # a bypass decides on the latch read again
                        basis = _Basis.read(settings)
                    guard, may_decide = _latch_disk(
                        settings,
                        guard,
                        may_decide,
                        reached_reserve=True,
                        hba_file=self.latest.get("archiver", {}).get("hba_file"),
                        basis=basis,
                    )
                    stale.update(
                        critical_disk=True,
                        disk_free_bytes=invalid.disk_free_bytes,
                        reserve_bytes=settings.wal_stop_free_gb * GIB,
                        disk_status="error",
                        detail=_DISK_RESERVE,
                        archive_status="error",
                        archive_detail=stale["detail"],
                    )
                elif (
                    self.latest.get("disk_status", "off") != "off"
                    or _pg_status(settings, client) != "unknown"
                ):
                    stale.update(
                        disk_status="error",
                        archive_status="error",
                        archive_detail=stale["detail"],
                    )
                stale.pop("pg_status", None)
                self.latest = stale
                if may_decide and guard.get("latched"):
                    enforce_stop(
                        client,
                        settings,
                        guard,
                        self._unlocked(
                            settings,
                            basis,
                            emergency,
                            local_only=local_only,
                            decided=decided,
                            reserve=reserve,
                        ),
                    )
                raise
            sampled_at = sample["sampled_at"]
            result = assess(
                settings, sample, self.latest or None, list(self.history), guard
            )
            if local_only and not result["critical_disk"] and not guard.get("latched"):
                return
            self.history.append(sample)
            # While storage is down, showing a sample before its probe would
            # report a healthy archive during every probe.
            if (
                result["critical_disk"]
                or guard.get("latched")
                or "storage" not in self.latest
            ):
                self.latest = result
            reserve = result["critical_disk"] and (
                result["disk_free_bytes"] <= result["reserve_bytes"]
            )
            may_decide = may_decide or (carried and reserve)
            decided = may_decide
            if result["critical_disk"]:
                if not decided:  # a bypass decides on the latch read again
                    basis = _Basis.read(settings)
                guard, may_decide = _latch_disk(
                    settings,
                    guard,
                    may_decide,
                    reached_reserve=reserve,
                    hba_file=sample.get("archiver", {}).get("hba_file", _MANAGED_HBA),
                    basis=basis,
                )
            if may_decide and guard.get("latched"):
                try:
                    enforce_stop(
                        client,
                        settings,
                        guard,
                        self._unlocked(
                            settings,
                            basis,
                            emergency,
                            local_only=local_only,
                            decided=decided,
                            reserve=reserve,
                        ),
                    )
                finally:
                    self.refresh_pg_status(settings, client)
                result = {
                    **self.latest,
                    "status": "error",
                    "detail": guard.get("reason")
                    or "Production disk protection is active",
                }
                self.latest = result
            if local_only:
                return
            # Remote failure cannot delay the local safety decision, here or in
            # another process.
            guarded.close()
            if (
                settings.backup is not None
                and sample["pg_status"] == "running"
                and not (guard.get("latched") and not guard.get("recovering"))
            ):
                from oduflow import walg

                storage = walg.storage_status(client, settings)
                result = {**result, "storage": storage}
                if storage["status"] == "error":
                    # Explains a backlog, but never hides another known cause.
                    for prefix in ("", "archive_"):
                        if result[f"{prefix}status"] != "error" or result[
                            f"{prefix}detail"
                        ] in {_STALLED, _QUEUE_CRITICAL, _UPLOAD_FAILED}:
                            result[f"{prefix}status"] = "error"
                            if result[f"{prefix}detail"] != _PAUSED:
                                result[f"{prefix}detail"] = storage["detail"]
                # Live evidence supersedes the last activation attempt: without
                # this, one transient preflight failure would keep /healthz and
                # the dashboard red forever (nothing else clears the record).
                if result["status"] == "ok" and storage["status"] == "ok":
                    walg.clear_readiness(settings)
            self.latest = result


def _monitor(settings: Settings) -> Monitor:
    with _registry_lock:
        return _monitors.setdefault(settings.base_data_dir, Monitor())


def _published_sample(settings: Settings) -> dict[str, Any]:
    try:
        with (Path(settings.base_data_dir) / "wal_status.json").open() as f:
            sample = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(sample, dict) or not isinstance(
        sample.get("sampled_at", 0), (int, float)
    ):
        return {}
    preflight = sample.get("preflight", {})
    if not isinstance(preflight, dict) or (
        preflight
        and not (
            isinstance(preflight.get("checked_at"), (int, float))
            and isinstance(preflight.get("detail"), str)
            and preflight.get("status") in ("ok", "pending", "error")
        )
    ):
        return {}
    if sample.get("status") not in ("ok", "warn", "off", "error") or not isinstance(
        sample.get("detail"), str
    ):
        return {}
    return sample


def status(settings: Settings) -> dict[str, Any]:
    monitor = _monitor(settings)
    # Readers never wait for sampling, S3, shutdown, or a recovery action.
    # The shared sample is diagnostic only: never feed it into safety decisions.
    result = copy.deepcopy(monitor.latest) or _published_sample(settings)
    guard = state(settings)
    result["guard"] = {
        key: value for key, value in guard.items() if key != "restart_policies"
    }
    result["configured"] = settings.backup is not None
    from oduflow import walg

    result["preflight"] = walg.readiness_status(settings) or result.get("preflight", {})
    if not 0 <= time.time() - result.get("sampled_at", 0) <= STALE_AFTER:
        result.update(
            disk_status="error",
            archive_status="error",
            archive_detail="WAL monitor has no fresh sample",
            status="error",
            detail="WAL monitor has no fresh sample",
            stale=True,
        )
    else:
        result["stale"] = False
    # Before a refused start, which may have nothing to do with the disk.
    result["disk_detail"] = result.get("detail", "")
    preflight = result["preflight"]
    checked_at = preflight.get("checked_at", 0)
    if (
        settings.backup is not None
        and preflight.get("status") in {"error", "pending"}
        # A record, not a readiness cache: it stops driving the overall status
        # once a newer live sample has superseded it. The short grace window
        # keeps a failure that lands between two ticks visible.
        and (
            checked_at >= result.get("sampled_at", 0)
            or time.time() - checked_at <= STALE_AFTER
        )
    ):
        result.update(
            status="error",
            detail=preflight["detail"],
            archive_status="error",
            archive_detail=preflight["detail"],
        )
    if guard.get("latched"):
        reason = guard.get("reason") or "Production disk protection is active"
        result.update(
            disk_status="error", disk_detail=reason, status="error", detail=reason
        )
    if settings.backup is not None and guard.get("paused"):
        for prefix in ("", "archive_"):
            if result.get(f"{prefix}status") in {"ok", "off"}:
                result[f"{prefix}status"] = "warn"
                result[f"{prefix}detail"] = _PAUSED
    return result


def control(
    settings: Settings, client: Any, action: str, confirm: str
) -> dict[str, Any]:
    if confirm != "ALL-PRODUCTIONS":
        raise PrerequisiteNotMetError(
            "Confirm ALL-PRODUCTIONS: this action affects the shared cluster"
        )
    monitor = _monitor(settings)
    with (
        monitor.lock,
        _guard_lock(settings, _GUARD_WAIT),
        ExitStack() as finished,
    ):
        finished.callback(monitor.refresh_pg_status, settings, client)
        guard = state(settings)
        from oduflow import walg

        if action in {"pause", "resume", "retry"}:
            if settings.backup is None:
                raise PrerequisiteNotMetError("WAL archiving is not configured")
            marker = Path(walg.conf_host_dir(settings)) / "archive-paused"
            if action == "pause":
                marker.parent.mkdir(parents=True, exist_ok=True)
                walg.mark_paused(settings)
                _set_paused(settings, True)
            elif action == "resume":
                walg.write_walg_config(settings)
                walg.apply_walg_config_ownership(settings, client)
                running = (
                    client.containers.get(settings.prod_db_container).status
                    == "running"
                )
                if running:
                    walg.ensure_managed_archive(client, settings)
                marker.unlink(missing_ok=True)
                _set_paused(settings, False)
            elif guard.get("paused"):
                raise PrerequisiteNotMetError("Resume archiving before retrying")
            if client.containers.get(settings.prod_db_container).status == "running":
                cancel_attempt(client, settings)
            elif action == "retry":
                raise PrerequisiteNotMetError("Production PostgreSQL is not running")
        elif action in {"recover", "release"}:
            if not guard.get("latched"):
                raise PrerequisiteNotMetError(
                    "Production disk protection is not active"
                )
            sample = sample_local(client, settings)
            if sample["disk_free_bytes"] < settings.wal_resume_free_gb * GIB:
                raise PrerequisiteNotMetError(
                    "Free more space before recovering production"
                )
            if assess(
                settings, sample, monitor.latest or None, list(monitor.history), guard
            )["critical_disk"]:
                raise PrerequisiteNotMetError(
                    "Disk space is still being consumed too quickly for safe recovery"
                )
            if action == "recover":
                # Without [backup] there is nothing to resume, and it is refused.
                if settings.backup is not None and guard.get("paused"):
                    raise PrerequisiteNotMetError(
                        "Resume WAL archiving before recovery"
                    )
                guard.update(recovering=False)
                enforce_stop(client, settings, guard)
                if guard.get("hba_file", _MANAGED_HBA) != _MANAGED_HBA:
                    raise PrerequisiteNotMetError(
                        "Recovery fencing requires the managed PostgreSQL HBA path"
                    )
                recovery_fence(client, settings, enabled=True)
                if settings.backup is not None:
                    walg.write_walg_config(settings)
                    walg.apply_walg_config_ownership(settings, client)
                # Persist the fence before starting. Release both monitor
                # locks while waiting so disk protection keeps sampling.
                guard.update(recovering=True, recovery_started_at=time.time())
                _save(settings, guard)
                client.containers.get(settings.prod_db_container).start()
            else:
                if not guard.get("recovering") or sample.get("pg_status") != "running":
                    raise PrerequisiteNotMetError(
                        "Start PostgreSQL recovery before releasing protection"
                    )
                if settings.backup is not None:
                    walg.ensure_managed_archive(client, settings)
                restore = {
                    **_policies.get(settings.base_data_dir, {}),
                    **guard.get("restart_policies", {}),
                }
                for container_id, policy in restore.items():
                    try:
                        client.containers.get(container_id).update(
                            restart_policy=policy
                        )
                    except docker.errors.NotFound:
                        continue
                released = {
                    **guard,
                    "latched": False,
                    "recovering": False,
                    "reason": "",
                    "restart_policies": {},
                }
                try:
                    recovery_fence(client, settings, enabled=False)
                    _save(settings, released)
                except Exception:
                    _emergency.add(settings.base_data_dir)
                    guard["recovering"] = False
                    enforce_stop(client, settings, guard)
                    raise
                _emergency.discard(settings.base_data_dir)
                _policies.pop(settings.base_data_dir, None)
                # Applications remain stopped; operators start the desired ones.
        else:
            raise PrerequisiteNotMetError("Unknown WAL control action")
    if action == "recover":
        from oduflow.docker_ops.system_ops import _wait_pg_ready

        _wait_pg_ready(
            client, settings, timeout=1800, container_name=settings.prod_db_container
        )
        with monitor.lock, _guard_lock(settings, _GUARD_WAIT):
            if not state(settings).get("recovering"):
                raise PrerequisiteNotMetError("Recovery interrupted by disk protection")
            if settings.backup is not None:
                walg.ensure_managed_archive(client, settings)
    # A CLI process has no sample of its own, and the shared one predates this.
    return {**status(settings), "pg_status": _pg_status(settings, client)}


def start_monitor(get_settings: Callable[[], Settings]) -> threading.Thread | None:
    settings = get_settings()
    if not settings.prod_enabled:
        return None
    monitor = _monitor(settings)
    with monitor.lock:
        if monitor.thread is not None and monitor.thread.is_alive():
            return monitor.thread

        def loop() -> None:
            from oduflow.docker_ops.client import get_client

            while True:
                try:
                    current = get_settings()
                    if current.prod_enabled:
                        monitor.tick(current, get_client())
                except _InvalidSample as exc:
                    logger.error("WAL monitor tick failed: %s", exc)
                except Exception:
                    logger.exception("WAL monitor tick failed")
                time.sleep(INTERVAL)

        monitor.thread = threading.Thread(
            target=loop, name="oduflow-wal-monitor", daemon=True
        )
        monitor.thread.start()
        return monitor.thread
