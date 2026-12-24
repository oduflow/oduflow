"""Granular lock manager for concurrent MCP tool execution.

Provides per-resource, per-team, and system-level locks so that operations on
different environments / services / volumes / teams can run in parallel while
operations on the same resource are serialised.

``acquire_env`` is a generic keyed lock: the key is an environment name for
environment tools, and a namespaced resource key (``svc:``, ``vol:``, ``prod:``,
…) for everything else. Only keys acquired *with* a ``team_id`` take part in the
team↔environment mutual exclusion, so narrow resource keys never block — and are
never blocked by — a team-wide operation.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from contextlib import contextmanager, suppress
from typing import Iterator, cast
from weakref import WeakValueDictionary

from oduflow.errors import BusyError, PrerequisiteNotMetError
from oduflow.naming import (
    get_db_name,
    get_template_db_name,
    pg_identifier,
    slugify_branch,
)

# Keys in the production keyspace. The system lock (cluster-wide PITR) and every
# `prod:` key are mutually exclusive; see acquire_system.
PROD_KEY_PREFIX = "prod:"


def _canonical_env_key(key: str, team_id: str | None = None) -> str:
    """Only trusted, pre-built keys omit the team and contain a colon."""
    if team_id is None and ":" in key:
        return key
    from oduflow.naming import validate_env_name

    return f"env:{team_id or '1'}:{slugify_branch(validate_env_name(key))}"


def _is_prod_key(key: str) -> bool:
    # The cluster of a service database is only known after looking it up.
    # Exclude PITR throughout lookup and mutation, even for a missing record.
    return key.startswith((PROD_KEY_PREFIX, "svc-db:"))


# -- resource lock keys -------------------------------------------------------
#
# One place builds every key string, because MCP tools (server.py) and the REST
# dashboard (web_ui.py) must lock the *same* resource under the *same* key or
# they simply do not see each other. Team-scoped builders take an unused `name`
# so every builder shares one signature and can be handed to `with_key_lock`.


def prod_lock_key(team_id: str, name: str) -> str:
    """Lock key for a production — team-scoped so two teams' same-named
    productions never contend."""
    # Include the exact-width case: it aliases every longer spelling with
    # the same prefix. Do not change the stored DB name of existing deployments.
    raw = f"oduflow_{team_id}_prod-{name}"
    if len(raw.encode()) >= 63:
        return f"{PROD_KEY_PREFIX}database:{pg_identifier(raw)}"
    return f"{PROD_KEY_PREFIX}{team_id}:{name}"


def needs_rename_lock(source: str, target: str, team_id: str) -> bool:
    """The source lock already excludes every name sharing its database."""
    from oduflow.naming import validate_env_name

    return bool(target) and get_db_name(source, team_id) != get_db_name(
        validate_env_name(target), team_id
    )


def service_lock_key(team_id: str, name: str) -> str:
    """One auxiliary service — create/update/delete/restart/exec/restore."""
    return f"svc:{team_id}:{name}"


def service_database_lock_key(team_id: str, name: str) -> str:
    """One PostgreSQL database managed for auxiliary services."""
    return f"svc-db:{team_id}:{name}"


def service_database_registry_key(team_id: str) -> str:
    """The team's *set* of managed databases: quota admission.

    Distinct from :func:`service_registry_key` so creating a database never
    contends with creating a service container or deleting a volume.
    """
    return f"svc-db-registry:{team_id}"


def service_registry_key(team_id: str, name: str = "") -> str:
    """The team's *set* of services: slot admission and volume-usage checks."""
    return f"svc-registry:{team_id}"


def template_lock_key(team_id: str, name: str) -> str:
    """One template — its directory, its PostgreSQL template DB, its metadata.

    Narrower than the team lock, which stays reserved for template mutations
    that remount *other* environments' filestores (see
    ``specs/0050-granular-resource-locks.md``). Operations that only build or
    edit a single template — importing a brand-new one, editing its
    metadata.json — take this key instead, so they no longer freeze every
    environment in the team. Mutations that do both take the team lock *and*
    this key; the two are taken in either order (``delete_template`` team-first,
    a staging ``attach_filestore`` key-first) without risk, because every
    acquire here is non-blocking — a lock-order inversion surfaces as a
    ``BusyError``, never as a deadlock.
    """
    return f"tpl:{get_template_db_name(name, team_id)}"


def volume_lock_key(team_id: str, name: str) -> str:
    """One managed Docker volume, including writes to files inside it."""
    return f"vol:{team_id}:{name}"


def service_preset_lock_key(team_id: str, name: str = "") -> str:
    """The team's saved service presets."""
    return f"preset:{team_id}"


def credentials_lock_key(team_id: str, name: str = "") -> str:
    """The team's git credential store."""
    return f"creds:{team_id}"


def team_secrets_lock_key(team_id: str, name: str = "") -> str:
    """The team's named-secrets store (secrets.json read-modify-write)."""
    return f"secrets:{team_id}"


def storage_stats_lock_key(team_id: str, name: str = "") -> str:
    """The team's storage-stats cache (storage_stats.json read-modify-write)."""
    return f"storage-stats:{team_id}"


def prod_backups_lock_key(team_id: str, name: str = "") -> str:
    """The team's snapshot/chunk store — prune vs. snapshot vs. restore."""
    return f"prod-backups:{team_id}"


def image_build_lock_key(team_id: str, name: str) -> str:
    """One image build job — serialises publish against retention cleanup."""
    return f"imgbuild:{team_id}:{name}"


def image_publish_lock_key(team_id: str, name: str) -> str:
    """One destination repository — keeps tag + push atomic across builds."""
    return f"imgpublish:{team_id}:{name}"


def image_cleanup_lock_key() -> str:
    """Removal of unused Docker images — server-wide, so not team-scoped."""
    return "images:cleanup"


def env_wake_key(team_id: str, env_name: str) -> str:
    """Auto-start of one environment (see :func:`keyed_mutex`)."""
    return f"wake:{team_id}:{slugify_branch(env_name)}"


_keyed_mutexes: WeakValueDictionary[str, threading.RLock] = WeakValueDictionary()
_keyed_mutexes_guard = threading.Lock()
_held_mutexes = threading.local()


@contextmanager
def keyed_mutex(key: str, data_dir: str = "") -> Iterator[None]:
    """Blocking, re-entrant mutex, shared across processes when data_dir is set.

    Unlike :class:`LockManager` keys — non-blocking, contention surfaced to the
    agent as ``BusyError`` — these guard read-then-write sections deep inside
    ``docker_ops`` that last milliseconds, where the caller has nothing better
    to do than wait, and which must hold across a call the tool layer cannot
    see (``update_service`` removing and re-creating a container).

    Lock ordering: always taken *after* the caller's ``LockManager`` key, never
    before, so the two orders cannot deadlock. Nothing under this mutex takes a
    ``LockManager`` lock. Re-entrant because ``update_service`` holds one across
    its delegation to ``create_service``.
    """
    with _keyed_mutexes_guard:
        lock = _keyed_mutexes.get(key)
        if lock is None:
            lock = threading.RLock()
            _keyed_mutexes[key] = lock
    with lock:
        # Keep the file descriptor only on the outermost acquisition in
        # this thread. A second flock on a new descriptor would self-deadlock.
        held: set[tuple[str, str]] = getattr(_held_mutexes, "keys", set())
        identity = (data_dir, key)
        if not data_dir or identity in held:
            yield
            return
        import fcntl

        directory = os.path.join(data_dir, ".locks")
        owner = _prepare_lock_dir(directory)
        path = os.path.join(
            directory, hashlib.sha256(("mutex:" + key).encode()).hexdigest()
        )
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if owner is not None and os.fstat(fd).st_uid != owner[0]:
                os.fchown(fd, *owner)
            fcntl.flock(fd, fcntl.LOCK_EX)
            _held_mutexes.keys = held
            held.add(identity)
            try:
                yield
            finally:
                held.remove(identity)
        finally:
            os.close(fd)


def _format_age(seconds: float) -> str:
    """Human-readable duration for a lock that is still held ('4m12s')."""
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


# -- progress of a lock holder -------------------------------------------------
#
# The holder of a long operation (a production deploy: fetch, a snapshot that
# can run for many minutes, module upgrades, health checks) reports its current
# step under the lock key it holds. A rejected caller's BusyError and the
# dashboard both read it, so "still working on the snapshot" is
# distinguishable from "hung". Module-level because the reporting code
# (docker_ops) has no handle on the LockManager instance; keys are unique per
# resource anyway.

_progress: dict[str, dict[str, object]] = {}
_progress_guard = threading.Lock()


def report_progress(key: str, phase: str, detail: str = "") -> None:
    """Record what the holder of *key* is doing now.

    *phase* is the step ("pre-update snapshot"); its timer restarts only when
    the phase changes. *detail* is free-form progress within the phase
    ("filestore 1200/12340 files") and may be updated as often as needed.
    """
    key = _canonical_env_key(key)
    now = time.monotonic()
    with _progress_guard:
        current = _progress.get(key)
        if current is None:
            _progress[key] = {
                "phase": phase,
                "detail": detail,
                "phase_since": now,
                "started": now,
            }
            return
        if current["phase"] != phase:
            current["phase"] = phase
            current["phase_since"] = now
        current["detail"] = detail


def clear_progress(key: str) -> None:
    with _progress_guard:
        _progress.pop(key, None)


def current_progress(key: str) -> dict[str, object] | None:
    """``{"phase", "detail", "phase_seconds", "seconds"}`` of *key*'s holder,
    or None when it reported nothing."""
    now = time.monotonic()
    with _progress_guard:
        current = _progress.get(key)
        if current is None:
            return None
        return {
            "phase": current["phase"],
            "detail": current["detail"],
            "phase_seconds": int(now - cast(float, current["phase_since"])),
            "seconds": int(now - cast(float, current["started"])),
        }


def describe_progress(key: str) -> str:
    """'pre-update snapshot (filestore 1200/12340 files) for 1m40s' — empty
    when the holder reported nothing."""
    progress = current_progress(key)
    if progress is None:
        return ""
    text = str(progress["phase"])
    if progress["detail"]:
        text += f" ({progress['detail']})"
    return f"{text} for {_format_age(cast(int, progress['phase_seconds']))}"


# Callers queued in acquire_env_blocking (dashboard and webhook deploys wait
# for a production's lock instead of failing). Until they get the lock they
# report nothing, so without this a queued deploy is invisible — and one that
# gives up on its timeout vanishes without a trace.
_waiters: dict[str, list[dict[str, object]]] = {}


def current_waiters(key: str) -> list[dict[str, object]]:
    """``[{"operation", "seconds"}]`` of the callers queued for *key*, oldest
    first."""
    now = time.monotonic()
    with _progress_guard:
        return [
            {
                "operation": waiter["operation"],
                "seconds": int(now - cast(float, waiter["since"])),
            }
            for waiter in _waiters.get(key, [])
        ]


def _describe_key(key: str, with_team: bool = False) -> str:
    """How a lock key reads in a message: "production 'erp'" for production
    keys (the raw 'prod:<team>:<name>' means nothing to the reader),
    "environment 'main'" otherwise. *with_team* names the team for messages
    that span teams."""
    if key.startswith("env:"):
        key = key.split(":", 2)[2]
    if key.startswith(PROD_KEY_PREFIX):
        parts = key.split(":", 2)
        if len(parts) < 3:
            # The cluster-wide key ("prod:__cluster__") has no team/name parts;
            # crashing here turned every contended scheduled base backup into a
            # ValueError instead of a clean BusyError.
            return "the production cluster"
        _prefix, team_id, name = parts
        suffix = f" of team '{team_id}'" if with_team else ""
        return f"production '{name}'{suffix}"
    return f"environment '{key}'"


class _Holder:
    """Which operation took a lock, and when."""

    __slots__ = ("operation", "acquired_at", "key", "_lock")

    def __init__(
        self, operation: str, key: str = "", lock: threading.Lock | None = None
    ) -> None:
        # Keep the acquired lock alive between acquire and release. Waiting
        # callers hold their own references until they leave the queue.
        self._lock = lock
        self.operation = operation
        self.acquired_at = time.monotonic()
        self.key = key

    def describe(self) -> str:
        """' (pull_and_apply, running for 4m12s)' — empty when unknown.

        With a reported progress: ' (update_production: pre-update snapshot
        for 1m40s; running for 2m15s)'.
        """
        age = _format_age(time.monotonic() - self.acquired_at)
        progress = describe_progress(self.key) if self.key else ""
        if progress:
            label = f"{self.operation}: {progress}" if self.operation else progress
            return f" ({label}; running for {age})"
        if self.operation:
            return f" ({self.operation}, running for {age})"
        return f" (running for {age})"


def _prepare_lock_dir(lock_dir: str) -> tuple[int, int] | None:
    """Create *lock_dir*; as root, return the uid/gid to give lock files.

    A root CLI or cron worker must not leave root-only lock files behind: a
    server running as the data directory's owner could no longer open them, and
    every one of its operations would fail. None when no change is needed.
    """
    os.makedirs(lock_dir, mode=0o700, exist_ok=True)
    if os.geteuid() != 0:
        return None
    parent = os.stat(os.path.dirname(os.path.abspath(lock_dir)))
    if parent.st_uid == 0:
        return None
    if os.stat(lock_dir).st_uid != parent.st_uid:
        os.chown(lock_dir, parent.st_uid, parent.st_gid)
    return parent.st_uid, parent.st_gid


class _ProcessBusy(BusyError):
    """Another process holds one of the file gates (named by ``gate``)."""

    def __init__(self, message: str, gate: str) -> None:
        super().__init__(message)
        self.gate = gate


class LockManager:
    """Thread-safe lock manager with per-environment and per-team granularity."""

    def __init__(self, lock_dir: str | None = None) -> None:
        self.lock_dir = lock_dir
        self._file_handles: dict[tuple[str, str], list[int]] = {}
        self._env_locks: WeakValueDictionary[str, threading.Lock] = (
            WeakValueDictionary()
        )
        self._team_locks: dict[str, threading.Lock] = {}
        self._active_team_locks: set[str] = set()
        self._env_lock_teams: dict[str, str] = {}
        self._active_env_databases: set[str] = set()
        self._active_env_counts_by_team: dict[str, int] = {}
        # A rejected caller cannot tell "still running" from "stuck". Record who
        # holds each lock and since when, so BusyError can say it (issue: agents
        # read a bare "in progress" as a stale lock and reach for restarts).
        self._env_holders: dict[str, _Holder] = {}
        self._team_holders: dict[str, _Holder] = {}
        # Keys currently held in the production keyspace, for the system lock's
        # mutual exclusion (and its holder hints).
        self._active_prod_keys: set[str] = set()
        self._system_holder: _Holder | None = None
        self._restart_pending = False
        self._map_lock = threading.Lock()  # protects dict access

    @staticmethod
    def _gate_path(lock_dir: str, gate: str) -> str:
        return os.path.join(lock_dir, hashlib.sha256(gate.encode()).hexdigest())

    def mark_holder(self, key: str) -> None:
        """Let other processes tell this holder of *key* from the previous one.

        Only its holder may call this. A timestamp needs no space, so it also
        works on a full disk.
        """
        if self.lock_dir:
            with suppress(OSError):
                os.utime(self._gate_path(self.lock_dir, "key:" + key))

    def holder_mark(self, key: str) -> int | None:
        """The mark of the last holder of *key*; None when it is unknown."""
        if self.lock_dir:
            with suppress(OSError):
                return os.stat(self._gate_path(self.lock_dir, "key:" + key)).st_mtime_ns
        return None

    def _acquire_files(
        self, kind: str, key: str, gates: list[tuple[str, bool]]
    ) -> None:
        """Use shared gates for readers, exclusive gates for team/system writers.

        Files are never unlinked: replacing an inode would split the lock space.
        All acquires are nonblocking, including mixed key/team acquisition.
        """
        # All acquisition paths pass here while holding _map_lock, including
        # in-memory locks. Nothing may start between reservation and exec.
        if self._restart_pending:
            raise BusyError("Server restart is pending. Try again after restart.")
        if not self.lock_dir:
            return
        import fcntl

        handles: list[int] = []
        gate = ""
        try:
            owner = _prepare_lock_dir(self.lock_dir)
            for gate, exclusive in gates:
                path = self._gate_path(self.lock_dir, gate)
                fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
                handles.append(fd)
                if owner is not None and os.fstat(fd).st_uid != owner[0]:
                    os.fchown(fd, *owner)
                fcntl.flock(
                    fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
                )
        except OSError as exc:
            for fd in handles:
                os.close(fd)
            if isinstance(exc, BlockingIOError):
                raise _ProcessBusy(
                    f"Another process holds {kind} '{key}'. Try again later.", gate
                ) from exc
            raise PrerequisiteNotMetError(
                f"Cannot take a lock under {self.lock_dir}: {exc}"
            ) from exc
        self._file_handles[kind, key] = handles

    def _release_files(self, kind: str, key: str) -> None:
        for fd in self._file_handles.pop((kind, key), []):
            os.close(fd)

    # -- environment locks --

    def _get_env_lock(self, env_name: str) -> threading.Lock:
        with self._map_lock:
            lock = self._env_locks.get(env_name)
            if lock is None:
                lock = threading.Lock()
                self._env_locks[env_name] = lock
            return lock

    def _env_holder_hint(self, env_name: str) -> str:
        holder = self._env_holders.get(env_name)
        return holder.describe() if holder else ""

    def _team_holder_hint(self, team_id: str) -> str:
        holder = self._team_holders.get(team_id)
        return holder.describe() if holder else ""

    def _system_holder_hint(self) -> str:
        holder = self._system_holder
        return holder.describe() if holder else ""

    def acquire_env(
        self, env_name: str, team_id: str | None = None, operation: str = ""
    ) -> None:
        raw_name = env_name
        env_name = _canonical_env_key(env_name, team_id)
        lock = self._get_env_lock(env_name)
        with self._map_lock:
            if team_id is not None and team_id in self._active_team_locks:
                raise BusyError(
                    f"Another team-level operation (team '{team_id}')"
                    f"{self._team_holder_hint(team_id)} is in progress. "
                    "Try again later."
                )
            if _is_prod_key(env_name) and self._system_holder is not None:
                raise BusyError(
                    f"A system-level operation{self._system_holder_hint()} is in "
                    "progress. Try again later."
                )
            if not lock.acquire(blocking=False):
                raise BusyError(
                    f"Another operation on {_describe_key(raw_name)}"
                    f"{self._env_holder_hint(env_name)} is in progress. "
                    "It is still running server-side — wait for it to finish "
                    "rather than restarting it."
                )
            gates = [("key:" + env_name, True)]
            # The full slug remains the release/progress key. A second gate
            # covers slugs that collide only after PostgreSQL adds the prefix.
            database = get_db_name(raw_name, team_id) if team_id is not None else None
            if database is not None:
                if database in self._active_env_databases:
                    lock.release()
                    raise BusyError(
                        f"Another operation on database '{database}' is in progress."
                    )
                gates.append(("database:" + database, True))
            if team_id is not None:
                gates.append(("team:" + team_id, False))
            if _is_prod_key(env_name):
                gates.append(("system", False))
            try:
                self._acquire_files("env", env_name, gates)
            except Exception:
                lock.release()
                raise
            self._env_holders[env_name] = _Holder(operation, env_name, lock)
            if _is_prod_key(env_name):
                self._active_prod_keys.add(env_name)
            if team_id is not None:
                self._env_lock_teams[env_name] = team_id
                if database is not None:
                    self._active_env_databases.add(database)
                self._active_env_counts_by_team[team_id] = (
                    self._active_env_counts_by_team.get(team_id, 0) + 1
                )

    def acquire_env_blocking(
        self, env_name: str, timeout: float, operation: str = ""
    ) -> bool:
        """Blocking acquire with a timeout — webhook-triggered production
        deploys queue behind a running one instead of dropping the push.
        Returns False when the timeout expires (caller skips the run).
        While waiting, the caller is listed by :func:`current_waiters`."""
        env_name = _canonical_env_key(env_name)
        deadline = time.monotonic() + timeout
        lock = self._get_env_lock(env_name)
        waiter: dict[str, object] = {"operation": operation, "since": time.monotonic()}
        with _progress_guard:
            _waiters.setdefault(env_name, []).append(waiter)
        try:
            if not lock.acquire(blocking=True, timeout=timeout):
                return False
            gates = [("key:" + env_name, True)]
            if _is_prod_key(env_name):
                gates.append(("system", False))
            while True:
                with self._map_lock:
                    if _is_prod_key(env_name) and self._system_holder is not None:
                        # A cluster-wide operation owns the production keyspace.
                        # Waiting it out is pointless here, so the caller skips
                        # this run exactly as it would on a timeout.
                        lock.release()
                        return False
                    try:
                        self._acquire_files("env", env_name, gates)
                    except _ProcessBusy as exc:
                        if exc.gate == "system":
                            # The same holds for a cluster-wide operation in
                            # another process (a CLI PITR).
                            lock.release()
                            return False
                    except Exception:
                        lock.release()
                        raise
                    else:
                        self._env_holders[env_name] = _Holder(operation, env_name, lock)
                        if _is_prod_key(env_name):
                            self._active_prod_keys.add(env_name)
                        return True
                # Another process holds the key's file lock: poll it until the
                # deadline, keeping this process's lock so no thread overtakes.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    lock.release()
                    return False
                time.sleep(min(0.05, remaining))
        finally:
            with _progress_guard:
                queue = [w for w in _waiters.get(env_name, []) if w is not waiter]
                if queue:
                    _waiters[env_name] = queue
                else:
                    _waiters.pop(env_name, None)

    def describe_env_holder(self, env_name: str, team_id: str | None = None) -> str:
        """Holder hint for callers that report contention without raising."""
        env_name = _canonical_env_key(env_name, team_id)
        with self._map_lock:
            return self._env_holder_hint(env_name)

    @contextmanager
    def env_lock(
        self, env_name: str, team_id: str | None = None, operation: str = ""
    ) -> Iterator[None]:
        """acquire_env/release_env as a context manager, for callers that
        need a secondary lock scoped to part of an operation."""
        self.acquire_env(env_name, team_id, operation=operation)
        try:
            yield
        finally:
            self.release_env(env_name, team_id)

    def release_env(self, env_name: str, team_id: str | None = None) -> None:
        env_name = _canonical_env_key(env_name, team_id)
        with self._map_lock:
            lock = self._env_locks.get(env_name)
            if lock is None:
                return
            try:
                lock.release()
            except RuntimeError:
                return
            self._release_files("env", env_name)
            self._env_holders.pop(env_name, None)
            clear_progress(env_name)
            self._active_prod_keys.discard(env_name)
            team_id = self._env_lock_teams.pop(env_name, None)
            if team_id is not None:
                self._active_env_databases.discard(
                    get_db_name(env_name.split(":", 2)[2], team_id)
                )
                count = self._active_env_counts_by_team.get(team_id, 0) - 1
                if count > 0:
                    self._active_env_counts_by_team[team_id] = count
                else:
                    self._active_env_counts_by_team.pop(team_id, None)

    # -- team locks --

    def _get_team_lock(self, team_id: str) -> threading.Lock:
        with self._map_lock:
            if team_id not in self._team_locks:
                self._team_locks[team_id] = threading.Lock()
            return self._team_locks[team_id]

    def acquire_team(self, team_id: str, operation: str = "") -> None:
        with self._map_lock:
            if team_id not in self._team_locks:
                self._team_locks[team_id] = threading.Lock()
            lock = self._team_locks[team_id]
            if team_id in self._active_team_locks or not lock.acquire(blocking=False):
                raise BusyError(
                    f"Another team-level operation (team '{team_id}')"
                    f"{self._team_holder_hint(team_id)} is in progress. "
                    "Try again later."
                )
            if self._active_env_counts_by_team.get(team_id, 0) > 0:
                # An environment-level operation is running under this team: a
                # team-wide operation would race it. Give the lock back.
                lock.release()
                busy = ", ".join(
                    f"'{env}'{self._env_holder_hint(env)}"
                    for env, tid in sorted(self._env_lock_teams.items())
                    if tid == team_id
                )
                raise BusyError(
                    f"An environment operation in team '{team_id}' is in "
                    f"progress: {busy}. Try again later."
                )
            try:
                self._acquire_files("team", team_id, [("team:" + team_id, True)])
            except Exception:
                lock.release()
                raise
            self._active_team_locks.add(team_id)
            self._team_holders[team_id] = _Holder(operation)

    def acquire_team_blocking(
        self, team_id: str, timeout: float, operation: str = "", poll: float = 0.5
    ) -> None:
        """Retry ``acquire_team`` until it succeeds or ``timeout`` expires.

        For callers that have already done expensive, discardable work before
        they need the team lock — ``attach_filestore`` stages a possibly
        multi-gigabyte source outside the lock, so failing the swap instantly
        would throw that staging away. Waiting a while for a concurrent
        environment operation to finish is far cheaper than re-staging.

        This polls rather than waiting on the mutex: a team acquire is gated
        not only by the lock itself but by ``_active_env_counts_by_team``,
        which is a counter, not something a thread can block on. On timeout the
        last ``BusyError`` propagates, so the caller behaves exactly as it does
        with the non-blocking acquire today.
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.acquire_team(team_id, operation=operation)
                return
            except BusyError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(poll, remaining))

    def release_team(self, team_id: str) -> None:
        with self._map_lock:
            lock = self._team_locks.get(team_id)
            if lock is None:
                return
            self._release_files("team", team_id)
            self._active_team_locks.discard(team_id)
            self._team_holders.pop(team_id, None)
            try:
                lock.release()
            except RuntimeError:
                pass

    @contextmanager
    def team_lock(self, team_id: str, operation: str = "") -> Iterator[None]:
        """acquire_team/release_team as a context manager, for callers that
        hold the team lock for only part of an operation — ``attach_filestore``
        stages its (possibly very large) source outside it and takes it only
        for the remount-and-swap window."""
        self.acquire_team(team_id, operation=operation)
        try:
            yield
        finally:
            self.release_team(team_id)

    @contextmanager
    def team_lock_blocking(
        self, team_id: str, timeout: float, operation: str = ""
    ) -> Iterator[None]:
        """``acquire_team_blocking``/``release_team`` as a context manager."""
        self.acquire_team_blocking(team_id, timeout, operation=operation)
        try:
            yield
        finally:
            self.release_team(team_id)

    # -- system lock --

    def acquire_system(self, operation: str = "") -> None:
        """Take the single system-wide lock (cluster PITR).

        Mutually exclusive with the whole production keyspace in both
        directions: no `prod:` key may be held when this is taken, and none may
        be taken while it is held. Environment and team locks are unaffected —
        a cluster restore does not touch development environments.
        """
        with self._map_lock:
            if self._system_holder is not None:
                raise BusyError(
                    f"A system-level operation{self._system_holder_hint()} is in "
                    "progress. Try again later."
                )
            if self._active_prod_keys:
                busy = ", ".join(
                    f"{_describe_key(key, with_team=True)}{self._env_holder_hint(key)}"
                    for key in sorted(self._active_prod_keys)
                )
                raise BusyError(
                    f"A production operation is in progress: {busy}. Try again later."
                )
            self._acquire_files("system", "system", [("system", True)])
            self._system_holder = _Holder(operation)

    def release_system(self) -> None:
        with self._map_lock:
            self._release_files("system", "system")
            self._system_holder = None

    def reserve_restart(self) -> None:
        """Atomically transition from idle to refusing new work."""
        with self._map_lock:
            if self._restart_pending:
                raise BusyError("A server restart is already pending.")
            if self._env_holders or self._team_holders or self._system_holder:
                raise BusyError("Operations are running. Wait for them to finish.")
            self._restart_pending = True

    def cancel_restart(self) -> None:
        with self._map_lock:
            self._restart_pending = False

    def active_operations(self) -> list[str]:
        """Human-readable list of operations holding a lock right now.

        A restart of the server would kill them half-way, so the Server
        settings console refuses to restart while this is non-empty.
        """
        with self._map_lock:
            busy = [
                f"{_describe_key(name, with_team=True)}{holder.describe()}"
                for name, holder in sorted(self._env_holders.items())
            ]
            busy += [
                f"team '{team_id}'{holder.describe()}"
                for team_id, holder in sorted(self._team_holders.items())
            ]
            if self._system_holder is not None:
                busy.append(f"system{self._system_holder.describe()}")
        return busy
