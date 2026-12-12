"""Automatic lifecycle management for idle environments.

A background daemon thread sweeps every team on an interval:

- a running environment with no recorded work for ``auto_stop_hours``
  (any env-scoped MCP tool call or dashboard lifecycle action counts as
  work; listing does not) is stopped;
- a stopped environment that nobody started for ``auto_delete_hours``
  after it stopped is deleted;
- the tombstoned leftovers (database, workspace) of a production removed by
  delete_production(drop_database=False) are purged ``prod_purge_hours``
  after the deletion (see production_ops.purge_deleted_productions).

Protected environments are exempt from both. Environments busy with another
operation (per-environment lock held) are skipped until the next sweep, so
the reaper never races agents. All actions are idempotent, so a second
oduflow process sweeping the same data dir is harmless.

Disable any behavior with ``0`` in ``oduflow.toml``::

    [lifecycle]
    auto_stop_hours = 48
    auto_delete_hours = 0
    prod_purge_hours = 0

A team may override the idle threshold (``0`` disables it for that team)::

    [team.avengers]
    auto_stop_hours = 168
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any

from oduflow import activity
from oduflow.docker_ops import env_ops
from oduflow.errors import BusyError, FlowError
from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings

logger = logging.getLogger("oduflow")

SWEEP_INTERVAL_SECONDS = 300


def _is_running(env: dict[str, Any]) -> bool:
    return any(c.get("status") == "running" for c in env.get("containers", []))


def _finished_before(env: dict[str, Any], cutoff: float) -> bool:
    """A restart and stop between sweeps can leave an older activity record."""
    for container in env.get("containers", []):
        if "finished" not in container:
            continue
        value = container["finished"]
        if not isinstance(value, str) or value.startswith("0001-01-01T"):
            return False
        # Docker emits RFC3339Nano. Python 3.10 needs a numeric UTC offset
        # and either three or six fractional digits for fromisoformat().
        normalized = re.sub(
            r"\.(\d+)",
            lambda match: "." + match[1][:6].ljust(6, "0"),
            value.replace("Z", "+00:00"),
        )
        finished = activity.parse_ts(normalized)
        if finished is None or finished >= cutoff:
            return False
    return True


def _still_eligible(
    settings: Settings,
    team: TeamSettings,
    candidate: dict[str, Any],
    record: dict[str, Any],
    *,
    running: bool,
) -> bool:
    """Revalidate the original decision under the environment lock."""
    name = candidate["env_name"]
    fresh = env_ops.list_environments(settings, team, lifecycle_env=name)
    current = next((env for env in fresh if env["env_name"] == name), None)
    if not current or current.get("protected") or not current.get("containers"):
        return False
    if (
        current["containers"] != candidate["containers"]
        or _is_running(current) != running
    ):
        return False
    if not running and any(
        c["status"] not in ("exited", "dead") for c in current["containers"]
    ):
        return False
    # A user may have finished an operation between the sweep and this lock.
    # The unchanged record already passed the threshold at sweep start.
    return activity.get_all(team).get(name.replace("/", "-")) == record


def _auto_stop(
    settings: Settings,
    team: TeamSettings,
    locks: LockManager,
    env: dict[str, Any],
    record: dict[str, Any],
    hours: int,
) -> None:
    env_name = env["env_name"]
    try:
        locks.acquire_env(env_name, team.team_id, operation="auto-stop")
    except BusyError:
        return  # an operation is in flight; it counts as activity anyway
    try:
        from oduflow.locking import env_wake_key, keyed_mutex

        with keyed_mutex(env_wake_key(team.team_id, env_name)):
            if not _still_eligible(settings, team, env, record, running=True):
                return
            env_ops.stop_environment(settings, team, env_name)
            activity.mark_stopped(team, env_name, by="auto")
        logger.info(
            "Auto-stopped environment '%s' of team %s (idle longer than %dh)",
            env_name,
            team.team_id,
            hours,
        )
    except FlowError as e:
        logger.debug("Auto-stop of '%s' skipped: %s", env_name, e)
    except Exception:
        logger.warning("Auto-stop of '%s' failed", env_name, exc_info=True)
    finally:
        locks.release_env(env_name, team.team_id)


def _auto_delete(
    settings: Settings,
    team: TeamSettings,
    locks: LockManager,
    env: dict[str, Any],
    record: dict[str, Any],
) -> None:
    env_name = env["env_name"]
    try:
        locks.acquire_env(env_name, team.team_id, operation="auto-delete")
    except BusyError:
        return
    try:
        from oduflow.locking import env_wake_key, keyed_mutex

        with keyed_mutex(env_wake_key(team.team_id, env_name)):
            if not _still_eligible(settings, team, env, record, running=False):
                return
            env_ops.delete_environment(settings, team, env_name)
        logger.info(
            "Auto-deleted environment '%s' (stopped longer than %dh)",
            env_name,
            settings.auto_delete_hours,
        )
    except FlowError as e:
        logger.debug("Auto-delete of '%s' skipped: %s", env_name, e)
    except Exception:
        logger.warning("Auto-delete of '%s' failed", env_name, exc_info=True)
    finally:
        locks.release_env(env_name, team.team_id)


def _purge_deleted_productions(
    settings: Settings, team: TeamSettings, locks: LockManager
) -> None:
    from oduflow.docker_ops import production_ops

    try:
        result = production_ops.purge_deleted_productions(
            settings,
            team,
            older_than_hours=settings.prod_purge_hours,
            locks=locks,
        )
    except Exception:
        logger.warning(
            "Purge of deleted productions failed for team %s",
            team.team_id,
            exc_info=True,
        )
        return
    for warning in result["warnings"]:
        logger.warning("Production purge (team %s): %s", team.team_id, warning)


def sweep(settings: Settings, locks: LockManager) -> None:
    """One pass over all teams. Safe to call concurrently with tool traffic."""
    now = time.time()
    delete_after = settings.auto_delete_hours * 3600

    for team in settings.teams.values():
        stop_hours = settings.auto_stop_hours_for(team)
        stop_after = stop_hours * 3600
        if settings.prod_purge_hours > 0:
            _purge_deleted_productions(settings, team, locks)
        try:
            envs = env_ops.list_environments(settings, team, lifecycle_env="")
        except Exception:
            logger.debug(
                "Reaper could not list environments for team %s",
                team.team_id,
                exc_info=True,
            )
            continue

        activity.prune(team, {e["env_name"] for e in envs})
        records = activity.get_all(team)

        for env in envs:
            env_name = env["env_name"]
            rec = records.get(env_name.replace("/", "-"), {})

            if _is_running(env):
                if rec.get("stopped_at"):
                    # Started outside our hooks (e.g. plain `docker start`).
                    activity.mark_started(team, env_name)
                    continue
                last = activity.parse_ts(rec.get("last_activity"))
                if last is None:
                    # First sighting: seed the clock instead of guessing.
                    activity.touch(team, env_name)
                    continue
                if (
                    stop_after > 0
                    and not env.get("protected")
                    and now - last > stop_after
                ):
                    _auto_stop(settings, team, locks, env, rec, stop_hours)
            else:
                stopped = activity.parse_ts(rec.get("stopped_at"))
                if stopped is None:
                    # Stopped before we could record it (manual docker stop,
                    # pre-upgrade environments): the delete clock starts now.
                    activity.mark_stopped(team, env_name, by="observed")
                    continue
                if (
                    delete_after > 0
                    and not env.get("protected")
                    and now - stopped > delete_after
                    and _finished_before(env, now - delete_after)
                ):
                    _auto_delete(settings, team, locks, env, rec)


def start_reaper(
    get_settings: Callable[[], Settings],
    locks: LockManager,
    interval: float = SWEEP_INTERVAL_SECONDS,
) -> threading.Thread | None:
    """Start the background sweep thread if any lifecycle policy is enabled."""
    settings = get_settings()
    overrides = {
        t.team_id: t.auto_stop_hours
        for t in settings.teams.values()
        if t.auto_stop_hours is not None
    }
    if overrides:
        logger.info(
            "Per-team auto-stop overrides (hours, 0 = off): %s",
            ", ".join(f"{tid}={h}" for tid, h in sorted(overrides.items())),
        )
    if (
        not settings.auto_stop_enabled
        and settings.auto_delete_hours <= 0
        and settings.prod_purge_hours <= 0
    ):
        logger.info("Environment auto-stop/auto-delete disabled by config")
        return None

    def loop() -> None:
        while True:
            time.sleep(interval)
            try:
                sweep(get_settings(), locks)
            except Exception:
                logger.warning("Reaper sweep failed", exc_info=True)

    thread = threading.Thread(target=loop, name="oduflow-reaper", daemon=True)
    thread.start()
    logger.info(
        "Environment reaper started (auto-stop after %dh idle, "
        "auto-delete after %dh stopped, sweep every %ds)",
        settings.auto_stop_hours,
        settings.auto_delete_hours,
        int(interval),
    )
    if settings.auto_delete_hours > 0:
        logger.warning(
            "auto_delete_hours=%d is ENABLED: unprotected environments stopped "
            "for longer than %dh will be PERMANENTLY DELETED (database and "
            "workspace). Set [lifecycle] auto_delete_hours = 0 to disable.",
            settings.auto_delete_hours,
            settings.auto_delete_hours,
        )
    if settings.prod_purge_hours > 0:
        logger.warning(
            "prod_purge_hours=%d is ENABLED: the database and workspace kept "
            "by a production deletion will be PERMANENTLY PURGED %dh after "
            "the deletion. Set [lifecycle] prod_purge_hours = 0 to disable.",
            settings.prod_purge_hours,
            settings.prod_purge_hours,
        )
    return thread
