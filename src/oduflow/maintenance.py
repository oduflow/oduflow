"""Schedules shared by /admin and a standalone, standard-library host runner."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any, TypedDict

DIRECTORY = "maintenance"
SCHEDULE_FILE = "schedule.json"
STATUS_FILE = "status.json"
HEARTBEAT_FILE = "heartbeat.json"
HISTORY_LIMIT = 20
OUTPUT_LIMIT = 4096
JOBS = {
    "refresh-template": "0 4 * * *",
    "cleanup": "0 5 * * *",
    "restart": "0 6 * * *",
}
_LOG = logging.getLogger(__name__)


class JobSchedule(TypedDict):
    enabled: bool
    cron: str


class Schedule(TypedDict):
    paused: bool
    jobs: dict[str, JobSchedule]


class Run(TypedDict):
    slot: str
    result: str
    detail: str
    started_at: str | None
    finished_at: str | None
    duration_seconds: float | None
    exit_code: int | None
    output: str
    output_truncated: bool


class StaleScheduleError(ValueError):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _read_json(path: Path, limit: int = 16384) -> Any:
    # Host cron can run as root. The API only writes small, regular JSON files.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"{path.name} must be a regular file.")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"{path.name} is too large.")
    return json.loads(raw)


def _write_json(path: Path, value: object) -> None:
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.write("\n")
            stream.flush()
            # A native server and the host dispatcher may use different UIDs.
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _cron_field(field: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        match = re.fullmatch(
            r"(\*|[0-9]{1,2})(?:-([0-9]{1,2}))?(?:/([0-9]{1,2}))?", part
        )
        if not match:
            raise ValueError(f"Invalid cron field {field!r}.")
        base, end, step = match.groups()
        if base == "*":
            if end:
                raise ValueError(f"Invalid cron range {part!r}.")
            first, last = low, high
        else:
            first = int(base)
            last = int(end) if end else high if step else first
        interval = int(step) if step else 1
        if not low <= first <= last <= high or interval == 0:
            raise ValueError(f"Invalid cron range or step {part!r}.")
        values.update(range(first, last + 1, interval))
    return values


class Cron:
    """Numeric five-field cron, evaluated in UTC, including Sunday aliases."""

    def __init__(self, expression: str) -> None:
        fields = expression.split()
        if len(fields) != 5 or len(expression) > 256:
            raise ValueError("Enter five cron fields (minute hour day month weekday).")
        self.minutes = sorted(_cron_field(fields[0], 0, 59))
        self.hours = sorted(_cron_field(fields[1], 0, 23))
        self.days = _cron_field(fields[2], 1, 31)
        self.months = _cron_field(fields[3], 1, 12)
        self.weekdays = {value % 7 for value in _cron_field(fields[4], 0, 7)}
        self.require_both_days = fields[2].startswith("*") or fields[4].startswith("*")

    def _matches_date(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        dom = day.day in self.days
        dow = (day.weekday() + 1) % 7 in self.weekdays
        return (dom and dow) if self.require_both_days else (dom or dow)

    def matches(self, now: datetime) -> bool:
        return (
            now.hour in self.hours
            and now.minute in self.minutes
            and self._matches_date(now.date())
        )

    def next_after(self, now: datetime) -> str | None:
        start = now.date()
        day = start
        # The Gregorian calendar repeats every 400 years.
        for _ in range(146098):
            if self._matches_date(day):
                for hour in self.hours:
                    if day == start and hour < now.hour:
                        continue
                    for minute in self.minutes:
                        if day != start or (hour, minute) > (now.hour, now.minute):
                            due = datetime(
                                day.year,
                                day.month,
                                day.day,
                                hour,
                                minute,
                                tzinfo=timezone.utc,
                            )
                            return due.isoformat(timespec="minutes")
            if day == date.max:
                break
            day += timedelta(days=1)
        return None


def _validate_schedule(value: object, *, legacy: bool = False) -> Schedule:
    if legacy and isinstance(value, dict) and set(value) == set(JOBS):
        jobs = {}
        for job, entry in value.items():
            time_value = entry.get("time") if isinstance(entry, dict) else None
            if not isinstance(time_value, str) or not re.fullmatch(
                r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", time_value
            ):
                raise ValueError(f"{job}: invalid legacy schedule.")
            hour, minute = map(int, time_value.split(":"))
            jobs[job] = {
                "enabled": entry.get("enabled"),
                "cron": f"{minute} {hour} * * *",
            }
        value = {"paused": False, "jobs": jobs}
    if not isinstance(value, dict) or set(value) != {"paused", "jobs"}:
        raise ValueError("Provide the pause state and the maintenance jobs.")
    paused, jobs = value["paused"], value["jobs"]
    if not isinstance(paused, bool):
        raise ValueError("Paused must be true or false.")
    if not isinstance(jobs, dict) or set(jobs) != set(JOBS):
        raise ValueError("Provide a schedule for each maintenance job.")
    schedule: dict[str, JobSchedule] = {}
    for job in JOBS:
        entry = jobs[job]
        if not isinstance(entry, dict) or set(entry) != {"enabled", "cron"}:
            raise ValueError(f"{job} requires enabled and cron fields.")
        enabled, expression = entry["enabled"], entry["cron"]
        if not isinstance(enabled, bool) or not isinstance(expression, str):
            raise ValueError(f"{job}: provide an enabled flag and a cron expression.")
        try:
            Cron(expression)
        except ValueError as exc:
            raise ValueError(f"{job}: {exc}") from exc
        schedule[job] = {"enabled": enabled, "cron": " ".join(expression.split())}
    return {"paused": paused, "jobs": schedule}


def _schedule(directory: Path) -> Schedule:
    value = _read_json(directory / SCHEDULE_FILE)
    if value is None:
        return {
            "paused": False,
            "jobs": {
                job: {"enabled": False, "cron": cron} for job, cron in JOBS.items()
            },
        }
    return _validate_schedule(value, legacy=True)


def _revision(schedule: Schedule) -> str:
    return hashlib.sha256(json.dumps(schedule, sort_keys=True).encode()).hexdigest()


def _status(directory: Path) -> tuple[str | None, dict[str, list[Run]]]:
    value = _read_json(directory / STATUS_FILE, limit=2 * 1024 * 1024)
    if value is None:
        return None, {}
    if "history" in value:
        return None, value["history"]
    # Preserve the last result from deployments with the daily-time dispatcher.
    history: dict[str, list[Run]] = {
        job: [
            {
                "started_at": None,
                "finished_at": None,
                "duration_seconds": None,
                "exit_code": None,
                "output": "",
                "output_truncated": False,
                "slot": run["slot"],
                "result": run["result"],
                "detail": run["detail"],
            }
        ]
        for job, run in value["runs"].items()
    }
    return value["heartbeat"], history


def _stamp(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def _recorded_at(run: Run) -> str:
    return run["finished_at"] or run["started_at"] or run["slot"]


def state(directory: Path) -> dict[str, Any]:
    now = _utcnow()
    legacy_heartbeat, history = _status(directory)
    heartbeat = _read_json(directory / HEARTBEAT_FILE)
    last_seen = heartbeat or legacy_heartbeat
    schedule = _schedule(directory)
    return {
        "ready": heartbeat is not None,
        "active": heartbeat is not None
        and now - datetime.fromisoformat(heartbeat) < timedelta(minutes=3),
        "heartbeat": last_seen,
        "revision": _revision(schedule),
        "paused": schedule["paused"],
        "jobs": {
            job: {
                **entry,
                "next_run": Cron(entry["cron"]).next_after(now)
                if entry["enabled"] and not schedule["paused"]
                else None,
            }
            for job, entry in schedule["jobs"].items()
        },
        "history": sorted(
            ({"job": job, **run} for job, runs in history.items() for run in runs),
            key=lambda run: run["finished_at"] or run["started_at"] or run["slot"],
            reverse=True,
        ),
    }


def save_schedule(directory: Path, value: object, revision: object) -> dict[str, Any]:
    schedule = _validate_schedule(value)
    if _revision(_schedule(directory)) != revision:
        raise StaleScheduleError("The schedule changed. Reload it before saving.")
    if _read_json(directory / HEARTBEAT_FILE) is None:
        raise ValueError(
            "Install or update the host dispatcher before saving a schedule."
        )
    _write_json(directory / SCHEDULE_FILE, schedule)
    return state(directory)


def _record(run: Run, job: str, result: str, detail: str) -> None:
    run["result"] = result
    run["detail"] = detail
    _LOG.info("%s %s: %s (%s)", run["slot"], job, result, detail)


def _claim(
    history: dict[str, list[Run]],
    job: str,
    slot: str,
    now: datetime,
    result: str,
    detail: str,
) -> None:
    running = result == "running"
    run: Run = {
        "slot": slot,
        "result": result,
        "detail": detail,
        "started_at": _stamp(now) if running else None,
        "finished_at": None if running else _stamp(now),
        "duration_seconds": None,
        "exit_code": None,
        "output": "",
        "output_truncated": False,
    }
    history.setdefault(job, []).append(run)
    _record(run, job, result, detail)


def _write_history(directory: Path, history: dict[str, list[Run]]) -> None:
    retained: dict[str, list[Run]] = {}
    for job, runs in history.items():
        ordered = sorted(runs, key=_recorded_at)
        retained[job] = [
            run for run in ordered[:-HISTORY_LIMIT] if run["result"] == "running"
        ] + ordered[-HISTORY_LIMIT:]
    _write_json(
        directory / STATUS_FILE,
        {"history": retained},
    )


def _run_job(
    directory: Path,
    status_lock: IO[str],
    job: str,
    slot: str,
    command: list[str],
    lock_fd: int,
) -> None:
    started = time.monotonic()
    tail = bytearray()
    truncated = False
    exit_code = None
    log_output = True
    try:
        with subprocess.Popen(
            command,
            pass_fds=(lock_fd,),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as process:
            assert process.stdout is not None
            while chunk := os.read(process.stdout.fileno(), 8192):
                if log_output:
                    try:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                    except OSError:
                        log_output = False
                tail.extend(chunk)
                if len(tail) > OUTPUT_LIMIT:
                    truncated = True
                    del tail[:-OUTPUT_LIMIT]
            exit_code = process.wait()
        result = "succeeded" if exit_code == 0 else "failed"
        detail = f"Exit code {exit_code}."
    except OSError:
        _LOG.exception("Could not run %s", job)
        result, detail = "failed", "Could not run the configured command."
    duration = round(time.monotonic() - started, 3)
    fcntl.flock(status_lock, fcntl.LOCK_EX)
    _, history = _status(directory)
    for run in history.get(job, []):
        if run["slot"] == slot:
            run["finished_at"] = _stamp(_utcnow())
            run["duration_seconds"] = duration
            run["exit_code"] = exit_code
            run["output"] = tail.decode(errors="replace")
            run["output_truncated"] = truncated
            _record(run, job, result, detail)
            _write_history(directory, history)
            break


def dispatch(directory: Path, lock_path: Path, commands: dict[str, list[str]]) -> None:
    """Process this UTC minute once. Cron invokes us again even during long runs."""
    with (
        lock_path.open("a") as maintenance_lock,
        lock_path.with_name(lock_path.name + ".status").open("a") as status_lock,
    ):
        fcntl.flock(status_lock, fcntl.LOCK_EX)
        now = _utcnow()
        slot = now.isoformat(timespec="minutes")
        _write_json(directory / HEARTBEAT_FILE, _stamp(now))
        _, history = _status(directory)
        schedule = _schedule(directory)
        due = [
            job
            for job, entry in schedule["jobs"].items()
            if not schedule["paused"]
            and entry["enabled"]
            and Cron(entry["cron"]).matches(now)
            and all(run["slot"] < slot for run in history.get(job, ()))
        ]
        try:
            fcntl.flock(maintenance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            for job in due:
                _claim(
                    history, job, slot, now, "skipped", "The maintenance lock was busy."
                )
            if due:
                _write_history(directory, history)
            return

        interrupted = False
        for job, runs in history.items():
            for run in runs:
                if run["result"] == "running":
                    run["finished_at"] = _stamp(now)
                    _record(run, job, "interrupted", "No exit status recorded.")
                    interrupted = True
        if not due:
            if interrupted:
                _write_history(directory, history)
            return

        job, *overlapping = due
        _claim(history, job, slot, now, "running", "Command started.")
        for other in overlapping:
            _claim(
                history,
                other,
                slot,
                now,
                "skipped",
                f"{job} had the same scheduled time.",
            )
        _write_history(directory, history)
        fcntl.flock(status_lock, fcntl.LOCK_UN)
        _run_job(
            directory, status_lock, job, slot, commands[job], maintenance_lock.fileno()
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Dispatch this minute's maintenance.")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--lock-file", type=Path, required=True)
    parser.add_argument("--script", type=Path, required=True)
    parser.add_argument("--restart-container", action="append", required=True)
    args = parser.parse_args()
    if not args.script.is_absolute():
        parser.error("--script needs an absolute path")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)sZ %(levelname)s %(message)s",
    )
    logging.Formatter.converter = time.gmtime
    dispatch(
        args.state_dir,
        args.lock_file,
        {
            "refresh-template": [str(args.script), "refresh-template"],
            "cleanup": [str(args.script), "cleanup"],
            "restart": ["docker", "restart", "--", *args.restart_container],
        },
    )


if __name__ == "__main__":
    main()
