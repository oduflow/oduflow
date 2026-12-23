"""The `race` control of scripts/wal_stand.py proves the race, not a crash."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "wal_stand.py"
_spec = importlib.util.spec_from_file_location("wal_stand", _SCRIPT)
assert _spec is not None and _spec.loader is not None
stand = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stand)

PG, OTHER, SINCE = "a" * 64, "b" * 64, 1000.0


def event(at, action, container=PG, exit_code=None):
    attributes = {"name": "oduflow-prod-db"}
    if exit_code is not None:
        attributes["exitCode"] = str(exit_code)
    return {
        "timeNano": int((SINCE + at) * 1e9),
        "Action": action,
        "Actor": {"ID": container, "Attributes": attributes},
    }


def stopped(at, action="die", code=0):
    """Docker's events of a `docker stop` that ends at *at*."""
    return [event(at - 0.5, "kill"), event(at, action, exit_code=code)]


def judge(events, stops, recorded=None):
    stops = [(container, SINCE + at) for container, at in stops]
    recorded = None if recorded is None else SINCE + recorded
    return stand.judge_race(events, stops, PG, recorded, SINCE)


def test_server_stop_before_the_recovery_was_recorded_proves_the_race():
    events = [event(1, "start"), *stopped(9), event(9.1, "stop")]
    for recorded in (None, 22):
        verdict = judge(events, [(PG, 8)], recorded)
        assert verdict["stopped_by_server"] is True
    assert verdict["pg_events"][0] == "start +1.0s"
    assert verdict["server_stops"] == ["pg +8.0s"]


@pytest.mark.parametrize(
    "events, stops, recorded",
    [
        # PostgreSQL crashed by itself while recovering: no stop by the server.
        ([event(1, "start"), event(9, "die", exit_code=1)], [], None),
        # Killed for memory, even while the server was stopping it.
        (
            [event(1, "start"), event(8.5, "oom"), *stopped(9, code=137)],
            [(PG, 8)],
            None,
        ),
        # Someone else stopped it: Docker's events alone name no initiator.
        ([event(1, "start"), *stopped(9), event(9.1, "stop")], [], None),
        # The server stopped another container.
        ([event(1, "start"), *stopped(9)], [(OTHER, 8)], None),
        # The CLI's own stop before it starts PostgreSQL.
        ([*stopped(0.5), event(1, "start")], [(PG, 0.2)], None),
        # The recovery was recorded first, as the fixed versions do.
        ([event(1, "start"), *stopped(30)], [(PG, 29)], 22),
        # The server began a stop that never reached the container.
        ([event(1, "start"), event(9, "die", exit_code=1)], [(PG, 8)], None),
        # A launch error: nothing happened to PostgreSQL at all.
        ([], [], None),
        # The call fell after one run ended; someone else stopped the next.
        (
            [event(1, "start"), event(5, "die", exit_code=1), event(9, "start")]
            + stopped(12),
            [(PG, 7)],
            None,
        ),
    ],
    ids=[
        "crash",
        "oom",
        "external stop",
        "other container",
        "stop before start",
        "recorded first",
        "no signal",
        "launch error",
        "between runs",
    ],
)
def test_anything_else_does_not_prove_the_race(events, stops, recorded):
    assert judge(events, stops, recorded)["stopped_by_server"] is False


def test_server_stops_are_read_from_its_log():
    log = (
        "INFO something\n"
        f"{stand.STOPS} {PG} at 1008.25\n"
        "wal-stand: holding the lock\n"
        f"{stand.STOPS} {OTHER} at 1009.5\n"
    )
    assert stand.server_stops(log) == [(PG, 1008.25), (OTHER, 1009.5)]


@pytest.mark.parametrize("status, told", [("running", True), ("exited", False)])
def test_server_tells_only_a_docker_stop_it_calls(status, told):
    """A protective stop of a container seen exited calls nothing."""
    probe = stand.SERVER.replace(
        "from oduflow.server import main\nmain()",
        "class Container:\n"
        f"    id, name, status = {PG!r}, 'oduflow-prod-db', {status!r}\n"
        "    def stop(self, timeout):\n"
        "        print('stopped', timeout)\n"
        "container = Container()\n"
        "print('result', wal_monitor._stop_container(container))\n"
        "assert 'stop' not in vars(container)\n",
    )
    assert probe != stand.SERVER
    done = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    stops = stand.server_stops(done.stderr)
    assert [container for container, _ in stops] == ([PG] if told else [])
    assert ("stopped 30" in done.stdout) is told


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize(
    "published",
    [
        [100.0, 100.0, 115.0, 115.0, None, 130.0],
        [None, 100.0, 100.0, 115.0, 130.0],  # counted from the first readable
    ],
)
def test_fresh_samples_while_the_recover_holds_the_lock(published):
    clock = _Clock()
    values = iter(published)
    fresh = stand.wait_fresh_samples(
        lambda: next(values), 2, 40, clock=clock, sleep=clock.sleep
    )
    assert fresh == [115.0, 130.0]


@pytest.mark.parametrize(
    "published",
    [
        [100.0],  # the server stopped sampling
        [100.0, 115.0],  # one sample, then a failing one that keeps its time
        [None],  # nothing readable at all
        [None, 100.0, 100.0, 115.0],  # unreadable at first: 100 is no advance
    ],
    ids=["stopped", "one sample", "unreadable", "unreadable at first"],
)
def test_no_fresh_samples_is_a_stand_failure(published):
    clock = _Clock()
    values = iter(published)
    last = [published[0]]

    def read():
        last[0] = next(values, last[0])
        return last[0]

    with pytest.raises(stand.StandFailure, match="fresh samples"):
        stand.wait_fresh_samples(read, 2, 40, clock=clock, sleep=clock.sleep)
