#!/usr/bin/env python3
"""WAL protection checks with a real Oduflow server, its CLI and Docker.

Destructive: uses the default Oduflow container names. Runs only on the Docker
engine enrolled in /etc/oduflow-test/engine-id (docs/internals.md).

    scripts/wal_stand.py prepare
    scripts/wal_stand.py race [--runs 20] [--slow 20]
    scripts/wal_stand.py disk | kill | hang | restart | s3
    scripts/wal_stand.py cleanup

Every command appends to ~/wal-stand/results.jsonl and exits 1 on a failure.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

import docker
import oduflow
from oduflow import wal_monitor as wal
from oduflow.docker_ops import system_ops
from oduflow.settings import Settings

ROOT = Path.home() / "wal-stand"
TOML = ROOT / "conf" / "oduflow.toml"
LOG = ROOT / "server.log"
META = ROOT / "meta.json"
APP, S3, FILL = "wal-stand-app", "wal-stand-s3", "wal-stand-fill"
PORT = 8000
GIB = 1024**3
SETTLE = 35  # two monitor samples
CLI = [str(Path(sys.executable).with_name("oduflow")), "--no-telemetry"]
HOLDING = "wal-stand: holding the lock"
TOOK = "wal-stand: took the lock"
GATED = "wal-stand: waiting to start"
# The real CLI, slower in one of two places. `ready`: PostgreSQL takes longer to
# become ready; the guard lock is free meanwhile. `lock`: `recover` keeps the
# lock longer, with PostgreSQL stopped and the recovery not recorded yet.
# Gated, it also starts on a line from stdin, before taking any lock, and tells
# when it takes the guard lock. Only `hang` needs that, and only versions with
# the guard lock have it: the control of `race` runs v1.95.0.
SLOW_CLI = f"""
import sys, time
from oduflow import wal_monitor
from oduflow.docker_ops import system_ops
place, delay = sys.argv.pop(1), float(sys.argv.pop(1))
gated = sys.argv.pop(1) == "gated"
module, name = dict(
    ready=(system_ops, "_wait_pg_ready"), lock=(wal_monitor, "recovery_fence")
)[place]
original = getattr(module, name)
def slow(*args, **kwargs):
    if place == "lock":
        print({HOLDING!r}, file=sys.stderr, flush=True)
    time.sleep(delay)
    return original(*args, **kwargs)
setattr(module, name, slow)
if gated:
    from contextlib import contextmanager
    guard_lock = wal_monitor._guard_lock
    @contextmanager
    def announced(*args, **kwargs):
        with guard_lock(*args, **kwargs):
            print({TOOK!r}, file=sys.stderr, flush=True)
            yield
    wal_monitor._guard_lock = announced
from oduflow.server import main
if gated:
    print({GATED!r}, file=sys.stderr, flush=True)
    sys.stdin.readline()
main()
"""
STOPS = "wal-stand: server stops"
# The real server, telling each Docker stop that its protection calls: the
# `race` control must prove that the server, not a crash or someone else,
# stopped PostgreSQL. A protective stop of a container it sees exited calls
# nothing, and is not told.
SERVER = f"""
import sys, time
from oduflow import wal_monitor
original = getattr(wal_monitor, "_stop_container", None)
if original is None:
    print("wal-stand: cannot trace protective stops", file=sys.stderr, flush=True)
else:
    def traced(container):
        stop = container.stop
        def told(*args, **kwargs):
            print(f"{STOPS} {{container.id}} at {{time.time()}}", file=sys.stderr, flush=True)
            return stop(*args, **kwargs)
        container.stop = told
        try:
            return original(container)
        finally:
            del container.stop
    wal_monitor._stop_container = traced
from oduflow.server import main
main()
"""
client: docker.DockerClient
server: subprocess.Popen | None = None
evidence: dict | None = None  # why the last run failed, where a scenario tells


def require_disposable_engine() -> docker.DockerClient:
    marker = Path("/etc/oduflow-test/engine-id")
    if not sys.platform.startswith("linux") or not marker.is_file():
        sys.exit(f"Refusing to run: no disposable engine enrolled in {marker}")
    engine = docker.DockerClient(base_url="unix:///var/run/docker.sock")
    if engine.info()["ID"] != marker.read_text().strip():
        sys.exit("Refusing to run: this is not the enrolled Docker engine")
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    os.environ["ODUFLOW_TOML"] = str(TOML)
    return engine


def settings() -> Settings:
    return Settings.from_toml(str(TOML))


def write_toml(stop_gb: float = 2, resume_gb: float = 4, backup: dict | None = None):
    meta = json.loads(META.read_text()) if META.exists() else {}
    meta.setdefault("token", secrets.token_hex(16))
    meta.update(stop_gb=stop_gb, resume_gb=resume_gb)
    ROOT.mkdir(exist_ok=True)
    META.write_text(json.dumps(meta))
    TOML.parent.mkdir(exist_ok=True)
    (ROOT / "data").mkdir(exist_ok=True)
    text = f"""[server]
bind = "127.0.0.1"
port = {PORT}
disable_telemetry = true
[storage]
data_dir = "{ROOT / "data"}"
[production]
enabled = true
[production.wal]
stop_free_gb = {stop_gb}
resume_free_gb = {resume_gb}
stop_within = 5
[team.1]
hostname = "localhost"
auth_token = "{meta["token"]}"
ui_password = "{meta["token"]}"
port_range = [52100, 52200]
"""
    if backup:
        text += "[backup]\n" + "".join(f'{k} = "{v}"\n' for k, v in backup.items())
    TOML.write_text(text)
    TOML.chmod(0o600)


def start_server(timeout: int = 900) -> None:
    global server
    with LOG.open("a") as log:
        server = subprocess.Popen(
            [sys.executable, "-c", SERVER, *CLI[1:], "--transport", "http"],
            stdout=log,
            stderr=log,
        )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server.poll() is not None:
            sys.exit(f"Server exited with {server.returncode}; see {LOG}")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=10)
            return
        except urllib.error.HTTPError:
            return  # it answers; a degraded verdict is not this check's concern
        except OSError:
            time.sleep(1)
    sys.exit(f"Server did not start; see {LOG}")


def stop_server() -> None:
    global server
    if server is not None:
        server.terminate()
        try:
            server.wait(60)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
    server = None


def control(action: str, slow: float = 0) -> subprocess.CompletedProcess:
    return subprocess.run(
        control_command(action, slow), text=True, capture_output=True, timeout=900
    )


def control_command(
    action: str, slow: float = 0, place: str = "ready", gated: bool = False
) -> list[str]:
    tail = ["wal", action, "--confirm", "ALL-PRODUCTIONS"]
    if slow:
        gate = "gated" if gated else "now"
        slow_cli = [sys.executable, "-c", SLOW_CLI, place, str(slow), gate]
        return [*slow_cli, "--no-telemetry", *tail]
    return [*CLI, *tail]


def log_since(offset: int) -> str:
    with LOG.open() as log:
        log.seek(offset)
        return log.read()


def pg():
    return client.containers.get(settings().prod_db_container)


def policy(container) -> str:
    return container.attrs["HostConfig"]["RestartPolicy"]["Name"]


def snapshot() -> dict:
    guard = wal.state(settings())
    database, app = pg(), client.containers.get(APP)
    return {
        "latched": bool(guard.get("latched")),
        "recovering": bool(guard.get("recovering")),
        "pg": database.status,
        "app": app.status,
        "pg_policy": policy(database),
        "app_policy": policy(app),
    }


def wait_for(timeout: float, **expected) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        now = snapshot()
        if all(now[k] == v for k, v in expected.items()):
            return now
        if time.monotonic() >= deadline:
            raise AssertionError(f"expected {expected} in {timeout}s, got {now}")
        time.sleep(1)


def check(stage: str, **expected) -> None:
    now = snapshot()
    wrong = {k: now[k] for k, v in expected.items() if now[k] != v}
    assert not wrong, f"{stage}: expected {expected}, got {now}"


def latch() -> None:
    """Latch the guard like a full disk would; the server does the stopping."""
    current = settings()

    def save():
        wal._save(
            current,
            {
                **wal.state(current),
                "latched": True,
                "recovering": False,
                "reason": "stand",
            },
        )

    if hasattr(wal, "_guard_lock"):
        with wal._guard_lock(current, 60):
            save()
    else:  # the version without the fix
        save()
    wait_for(120, pg="exited", app="exited", latched=True)


def reset() -> None:
    """Return to a healthy cluster without any monitor running."""
    stop_server()
    if wal.state(settings()).get("latched"):
        for action in ("recover", "release"):
            done = control(action)
            assert done.returncode == 0, f"reset {action}: {done.stderr[-2000:]}"
    for container in (pg(), client.containers.get(APP)):
        container.update(restart_policy={"Name": "unless-stopped"})
        container.start()
    start_server()
    wait_for(120, pg="running", app="running", latched=False)


def recover_and_release(slow: float = 0) -> None:
    time.sleep(random.uniform(0, wal.INTERVAL))  # any phase of the monitor
    done = control("recover", slow)
    assert done.returncode == 0, f"recover failed: {done.stderr[-2000:]}"
    reported = json.loads(done.stdout[done.stdout.index("{") :]).get("pg_status")
    time.sleep(SETTLE)
    check("after recover", pg="running", app="exited", latched=True, recovering=True)
    assert reported == "running", f"recover reported pg_status={reported}"
    time.sleep(random.uniform(0, wal.INTERVAL))
    release()


def release() -> None:
    done = control("release")
    assert done.returncode == 0, f"release failed: {done.stderr[-2000:]}"
    time.sleep(SETTLE)
    check(
        "after release",
        pg="running",
        latched=False,
        recovering=False,
        pg_policy="unless-stopped",
        app_policy="unless-stopped",
    )
    code, _ = pg().exec_run(
        ["test", "!", "-e", "/var/lib/postgresql/data/.oduflow-wal-pg_hba.conf"]
    )
    assert code == 0, "after release: the recovery connection fence is still there"


def race(slow: float) -> None:
    global evidence
    latch()
    since, offset = time.time(), LOG.stat().st_size
    try:
        recover_and_release(slow)
    except BaseException:
        try:
            evidence = race_evidence(since, offset)
        except Exception as exc:  # the race's own error matters more
            evidence = {"stopped_by_server": False, "error": repr(exc)}
        print(f"race evidence: {json.dumps(evidence)}", flush=True)
        raise


def race_evidence(since: float, offset: int) -> dict:
    """Whether the server stopped the PostgreSQL that `recover` had started,
    before the recovery was recorded: the race the control must reproduce."""
    current = settings()
    pg_id = pg().id
    events = list(
        client.events(
            since=int(since),
            until=int(time.time()) + 1,
            decode=True,
            filters={"type": "container", "container": current.prod_db_container},
        )
    )
    stops = server_stops(log_since(offset))
    recorded = wal.state(current).get("recovery_started_at")
    if not isinstance(recorded, (int, float)) or recorded < since:
        recorded = None  # left by an earlier run
    return judge_race(events, stops, pg_id, recorded, since)


def server_stops(log: str) -> list[tuple[str, float]]:
    """The protective stops the server began: container ID and time."""
    stops = []
    for line in log.splitlines():
        if line.startswith(STOPS):
            container, _, at = line[len(STOPS) :].split()
            stops.append((container, float(at)))
    return stops


def judge_race(
    events: list[dict],
    stops: list[tuple[str, float]],
    pg_id: str,
    recorded: float | None,
    since: float,
) -> dict:
    """A run fails the race only if, within one run of the PostgreSQL
    container, the server called Docker to stop it after it was started, Docker
    then sent it a signal and it exited, without running out of memory, all
    before the recovery was recorded. A crash, an OOM kill or a stop by anyone
    else lacks the server's call in that run."""
    seen = sorted(
        (
            event["timeNano"] / 1e9,
            event.get("Action") or event.get("status"),
            event.get("Actor", {}).get("Attributes", {}).get("exitCode"),
        )
        for event in events
        if (event.get("Actor", {}).get("ID") or event.get("id")) == pg_id
        and (event.get("Action") or event.get("status"))
        in {"start", "kill", "die", "stop", "oom"}
    )
    proven = []
    for container, at in stops:
        if container != pg_id:
            continue
        started = [t for t, what, _ in seen if what == "start" and t < at]
        died = [t for t, what, _ in seen if what == "die" and t > at]
        if not started or not died or (recorded is not None and died[0] >= recorded):
            continue
        start, end = started[-1], died[0]
        run = [what for t, what, _ in seen if start < t <= end]
        if run.count("die") != 1 or "start" in run:
            continue  # the call fell between two runs, not in one
        signalled = [what for t, what, _ in seen if at <= t <= end]
        if "oom" not in run and "kill" in signalled:
            proven.append(at)
    return {
        "pg_events": [
            f"{what} +{t - since:.1f}s" + (f" exit={code}" if code is not None else "")
            for t, what, code in seen
        ],
        "server_stops": [
            f"{'pg' if container == pg_id else container[:12]} +{at - since:.1f}s"
            for container, at in stops
        ],
        "recovering_at": None if recorded is None else f"+{recorded - since:.1f}s",
        "stopped_by_server": bool(proven),
    }


def disk(_: float) -> None:
    """A really full disk: the server process that tripped must accept release."""
    client.volumes.create(FILL)
    fill = {FILL: {"bind": "/fill", "mode": "rw"}}
    image = settings().postgres_image
    try:
        client.containers.run(
            image,
            entrypoint=["fallocate", "-l", str(6 * GIB), "/fill/file"],
            volumes=fill,
            remove=True,
            user="root",
        )
        wait_for(120, pg="exited", app="exited", latched=True)
        early = control("recover")
        assert early.returncode != 0, "recover was accepted on a full disk"
    finally:
        client.volumes.get(FILL).remove(force=True)
    recover_and_release()


def start_recover(delay: float, place: str, gated: bool = False) -> subprocess.Popen:
    with LOG.open("a") as log:
        return subprocess.Popen(
            control_command("recover", delay, place, gated),
            stdin=subprocess.PIPE if gated else subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            text=True,
        )


def wait_logged(
    cli: subprocess.Popen, offset: int, line: str, timeout: float = 120
) -> float:
    """Wait for *cli* to log *line*; the time it was seen."""
    deadline = time.monotonic() + timeout
    while line not in log_since(offset):
        assert cli.poll() is None, f"recover exited with {cli.returncode}; see {LOG}"
        assert time.monotonic() < deadline, f"no {line!r} in {timeout}s; see {LOG}"
        time.sleep(0.05)
    return time.monotonic()


def wait_holding(cli: subprocess.Popen, offset: int) -> None:
    wait_logged(cli, offset, HOLDING)


class StandFailure(AssertionError):
    """The stand, not Oduflow, failed: the run proves nothing."""


def published_sample() -> float | None:
    """When the server took the sample it published last; None if unreadable.

    A failed sample is published with the time of the last good one.
    """
    published = Path(settings().base_data_dir) / "wal_status.json"
    try:
        value = json.loads(published.read_text()).get("sampled_at")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, (int, float)) else None


def wait_fresh_samples(
    read: Callable[[], float | None],
    count: int,
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[float]:
    """Wait for *count* samples newer than the one published now.

    The first time that can be read is where counting starts: one that is
    unreadable at first counts nothing as fresh.
    """
    last = read()
    fresh: list[float] = []
    deadline = clock() + timeout
    while len(fresh) < count:
        if clock() >= deadline:
            raise StandFailure(
                f"the server published {len(fresh)} of {count} fresh samples in "
                f"{timeout:.0f}s while the recover held the lock: is it sampling? "
                f"see {LOG}"
            )
        sleep(0.2)
        now = read()
        if now is None:
            continue
        if last is None:
            last = now
        elif now > last:
            fresh.append(now)
            last = now
    return fresh


def wait_sample() -> float:
    """Wait for the server to publish a sample; it sleeps a full interval then."""
    published = Path(settings().base_data_dir) / "wal_status.json"
    before = published.stat().st_mtime_ns
    deadline = time.monotonic() + 3 * wal.INTERVAL
    while published.stat().st_mtime_ns == before:
        assert time.monotonic() < deadline, "the server publishes no samples"
        time.sleep(0.05)
    return time.monotonic()


def started_holder() -> subprocess.Popen:
    """A `recover` that keeps the lock while protection has something to stop."""
    latch()
    offset = LOG.stat().st_size
    cli = start_recover(900, "lock")
    try:
        wait_holding(cli, offset)
        pg().start()  # by someone else: `recover` has not come to it yet
        wait_for(30, pg="running")
    except BaseException:
        cli.kill()
        cli.wait()
        raise
    return cli


def recover_after(holder: subprocess.Popen) -> None:
    """A new `recover` is not taken for the dead one: nobody acts under it."""
    offset = LOG.stat().st_size
    cli = start_recover(SETTLE + 15, "lock", gated=True)  # across two samples
    try:
        # The dead one keeps the system lock of the CLI too, and the CLI does
        # not wait for that. So the new one starts only once the holder is
        # dead, right after a sample: the server takes no lock until its next
        # one, and the guard lock goes to the new `recover` directly.
        wait_logged(cli, offset, GATED)
        sampled = wait_sample()
        holder.kill()
        holder.wait()
        assert cli.stdin is not None
        cli.stdin.write("\n")
        cli.stdin.close()
        took = wait_logged(cli, offset, TOOK, wal.INTERVAL)
        assert took - sampled < wal.INTERVAL / 2, (
            f"the guard lock took {took - sampled:.1f}s to change hands: "
            "the server may have taken it in between; run again"
        )
        wait_holding(cli, offset)
        # Every protective stop rewrites this file, even with nothing to stop.
        guard = Path(wal._path(settings()))
        before = guard.stat().st_mtime_ns
        # A server that stopped sampling would not act either: two fresh
        # samples while the new `recover` holds the lock, or the stand failed.
        wait_fresh_samples(published_sample, 2, 2 * wal.INTERVAL + 10)
        assert cli.poll() is None, f"recover exited early; see {LOG}"
        assert guard.stat().st_mtime_ns == before, "protection acted under a recover"
        assert cli.wait(300) == 0, f"recover failed; see {LOG}"
    finally:
        cli.kill()
        cli.wait()
    time.sleep(SETTLE)
    check("after recover", pg="running", app="exited", latched=True, recovering=True)
    release()


def kill(_: float) -> None:
    """A killed CLI releases the lock; protection resumes by itself."""
    cli = started_holder()
    try:
        time.sleep(SETTLE)
        check("while the CLI works", pg="running", latched=True)
    finally:
        cli.kill()
        cli.wait()
    wait_for(90, pg="exited", latched=True)
    recover_and_release()


def hang(_: float) -> None:
    """A stopped CLI keeps the lock, but protection resumes after 3 minutes."""
    cli = started_holder()
    try:
        cli.send_signal(signal.SIGSTOP)
        offset = LOG.stat().st_size
        began = time.monotonic()
        time.sleep(120)
        check("two minutes into the hang", pg="running", latched=True)
        wait_for(180, pg="exited", latched=True)
        print(f"protection resumed after {time.monotonic() - began:.0f}s")
        assert "without its lock" in log_since(offset), "no warning in the server log"
        recover_after(cli)
    finally:
        cli.kill()
        cli.wait()


def restart(_: float) -> None:
    """A server starting in the middle of a recovery must not undo it."""
    latch()
    cli = start_recover(45, "ready")
    try:
        wait_for(120, pg="running")
        stop_server()
        start_server()
        assert cli.wait(300) == 0, f"recover failed; see {LOG}"
    finally:
        cli.kill()
        cli.wait()
    time.sleep(SETTLE)
    check("after restart", pg="running", latched=True, recovering=True)
    release()


def wal_status() -> dict:
    output = subprocess.run(
        [*CLI, "wal", "status"], text=True, capture_output=True, check=True
    ).stdout
    return json.loads(output[output.index("{") :])


def wait_archive_ok(timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while (now := wal_status()).get("archive_status") != "ok" or (
        now.get("storage") or {}
    ).get("status") != "ok":
        assert time.monotonic() < deadline, f"archiving is not healthy: {now}"
        time.sleep(5)


def events(offset: int, name: str) -> int:
    return log_since(offset).count(f"event={name}")


def s3(_: float) -> None:
    """Storage outage: production keeps running, alerts every five minutes."""
    from oduflow import s3_client

    meta = json.loads(META.read_text())
    gateway = client.networks.get("bridge").attrs["IPAM"]["Config"][0]["Gateway"]
    for variable in ("no_proxy", "NO_PROXY"):
        os.environ[variable] = ",".join(filter(None, [os.getenv(variable), gateway]))
    key, secret = secrets.token_hex(10), secrets.token_hex(24)
    identities = ROOT / "s3.json"
    identities.write_text(
        json.dumps(
            {
                "identities": [
                    {
                        "name": "stand",
                        "credentials": [{"accessKey": key, "secretKey": secret}],
                        "actions": ["Admin", "Read", "Write", "List", "Tagging"],
                    }
                ]
            }
        )
    )
    storage = client.containers.run(
        "chrislusf/seaweedfs:3.80",
        "server -dir=/data -s3 -s3.config=/etc/s3.json -volume.max=2 "
        "-master.volumeSizeLimitMB=100",
        name=S3,
        detach=True,
        volumes={str(identities): {"bind": "/etc/s3.json", "mode": "ro"}},
        ports={"8333/tcp": (gateway, None)},
    )
    try:
        storage.reload()
        port = storage.ports["8333/tcp"][0]["HostPort"]
        backup = {
            "bucket": "wal-stand",
            "access_key": key,
            "secret_key": secret,
            "endpoint": f"http://{gateway}:{port}",
            "region": "us-east-1",
        }
        stop_server()
        write_toml(meta["stop_gb"], meta["resume_gb"], backup)
        bucket = s3_client.make_client(settings().backup)
        deadline = time.monotonic() + 90
        while True:
            try:
                bucket.create_bucket(Bucket=backup["bucket"])
                bucket.put_object(Bucket=backup["bucket"], Key="ready", Body=b"ready")
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
        start_server()
        wait_archive_ok(600)

        offset = LOG.stat().st_size
        storage.pause()
        try:
            user = settings().db_user
            for sql in ("pg_create_restore_point('stand')", "pg_switch_wal()"):
                code, output = pg().exec_run(
                    ["psql", "-U", user, "-d", "postgres", "-Atc", f"SELECT {sql}"]
                )
                assert code == 0, output
            time.sleep(360)
            check("during the outage", pg="running", app="running", latched=False)
            status = wal_status()
            assert status["archive_status"] == "error", status
            alerts = events(offset, "wal_archive_degraded")
            # At once and after five minutes; one more if severity rose between.
            assert 2 <= alerts <= 3, f"{alerts} alerts in six minutes"
        finally:
            storage.unpause()
        wait_archive_ok(600)
        time.sleep(SETTLE)
        recovered = events(offset, "wal_archive_recovered")
        assert recovered == 1, f"{recovered} recovery events"
    finally:
        stop_server()
        write_toml(meta["stop_gb"], meta["resume_gb"])
        storage.remove(force=True, v=True)
        start_server()


def prepare() -> None:
    write_toml()
    start_server()
    current = settings()
    system_ops.ensure_prod_infra(client, current, force=True)
    image = current.postgres_image
    # A stand-in for production Odoo: protection finds it by its labels.
    client.containers.run(
        image,
        entrypoint=["sleep", "infinity"],
        name=APP,
        init=True,
        detach=True,
        restart_policy={"Name": "unless-stopped"},
        labels={current.managed_label: "true", "oduflow.prod": "true"},
    )
    client.images.pull("chrislusf/seaweedfs", tag="3.80")
    free = wal.sample_local(client, current)["disk_free_bytes"] / GIB
    assert free >= 20, f"{free:.1f} GiB free; the stand needs at least 20"
    # `disk` takes 6 GiB: enough to trip, and returning it is enough to recover.
    write_toml(round(free - 4, 1), round(free - 2, 1))
    stop_server()
    start_server()
    wait_for(120, pg="running", app="running", latched=False)
    print(f"ready: {free:.1f} GiB free, config {TOML}")


def cleanup() -> None:
    for name in (APP, S3):
        try:
            client.containers.get(name).remove(force=True, v=True)
        except docker.errors.NotFound:
            pass
    print("Now run:  ODUFLOW_TOML=%s oduflow --no-telemetry destroy" % TOML)


def main() -> None:
    global client, evidence
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    scenarios = {f.__name__: f for f in (race, disk, kill, hang, restart, s3)}
    parser.add_argument("command", choices=["prepare", "cleanup", *scenarios])
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--slow", type=float, default=0, help="seconds PG is not ready")
    args = parser.parse_args()
    client = require_disposable_engine()
    print(f"oduflow: {oduflow.__path__[0]}")
    failed = 0
    try:
        if args.command in ("prepare", "cleanup"):
            globals()[args.command]()
            return
        reset()
        for run in range(1, args.runs + 1):
            error, evidence = "", None
            try:
                scenarios[args.command](args.slow)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                failed += 1
            record = {
                "at": time.strftime("%FT%T%z"),
                "code": oduflow.__path__[0],
                "scenario": args.command,
                "slow": args.slow,
                "run": run,
                "ok": not error,
                "error": error,
                "state": snapshot(),
            }
            if evidence is not None:
                record["evidence"] = evidence
            with (ROOT / "results.jsonl").open("a") as results:
                results.write(json.dumps(record) + "\n")
            print(f"{args.command} {run}/{args.runs}: {error or 'ok'}", flush=True)
            reset()
    finally:
        stop_server()
    print(f"{args.command}: {args.runs - failed}/{args.runs} passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
