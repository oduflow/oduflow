"""Wall-time and byte limits for synchronous Docker and HTTP operations."""

from __future__ import annotations

import logging
import shlex
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import suppress
from contextvars import ContextVar
from typing import Any, TypeVar

from docker.errors import APIError
from docker.models.containers import Container
from docker.types import CancellableStream
from requests.exceptions import ConnectionError as RequestConnectionError
from requests.exceptions import Timeout as RequestTimeout

from oduflow.errors import BusyError, FlowError

T = TypeVar("T")
logger = logging.getLogger("oduflow")
MAX_BYTES = 10_000_000
_TAIL_MARKER = b"[earlier output truncated]\n"
# The 5 seconds of timeout -k plus slack for exec start and stream drain.
_GRACE = 15
# An SDK call can outlive a disconnected peer. Keep its slot until it exits.
_slots = threading.BoundedSemaphore(40)
# A deadline releases the caller, but the SDK worker owns its team's I/O
# reservation until it actually stops. Other teams can still make progress.
team_io: ContextVar[threading.BoundedSemaphore | None] = ContextVar(
    "team_io", default=None
)


def with_deadline(fn: Callable[[], T], seconds: float) -> T:
    team = team_io.get()
    if team is not None and not team.acquire(blocking=False):
        raise BusyError("Too many pending I/O operations for this team.")
    if not _slots.acquire(blocking=False):
        if team is not None:
            team.release()
        raise BusyError("Too many pending I/O operations.")

    def release() -> None:
        _slots.release()
        if team is not None:
            team.release()

    result: Future[T] = Future()

    def run() -> None:
        try:
            result.set_result(fn())
        except BaseException as exc:
            result.set_exception(exc)
        finally:
            release()

    try:
        threading.Thread(target=run, daemon=True, name="bounded-io").start()
    except Exception:
        release()
        raise
    try:
        return result.result(timeout=seconds)
    except FutureTimeout as exc:
        raise FlowError(f"Operation exceeded {seconds:g} seconds.") from exc


def collect(
    chunks: Iterable[Any],
    *,
    demux: bool = False,
    limit: int = MAX_BYTES,
    keep_tail: bool = False,
) -> Any:
    """Stop reading at the cap. Never pass partial structured output as valid.

    keep_tail is for logs of work that must run to completion, such as an
    Odoo upgrade. Keep reading and return the tail, including its truncation
    marker within the byte limit when there is room for both.
    """
    buffers = [bytearray(), bytearray()]
    remaining = limit
    truncated = False
    try:
        for chunk in chunks:
            for index, part in enumerate(chunk if demux else (chunk,)):
                if not part:
                    continue
                if keep_tail and not demux:
                    buffers[0].extend(part)
                    if len(buffers[0]) > limit:
                        del buffers[0][: len(buffers[0]) - limit]
                        truncated = True
                    continue
                remaining -= len(part)
                if remaining < 0:
                    raise FlowError(
                        f"Output exceeds {limit} bytes. Narrow the request."
                    )
                buffers[index].extend(part)
    finally:
        close = getattr(chunks, "close", None)
        if close:
            # Some transports do not support explicit stream cancellation.
            with suppress(Exception):
                close()
        if isinstance(chunks, CancellableStream):
            # docker-py 7.x cancels the socket but leaves the HTTP response
            # open. Close it while its buffered reader is still alive.
            with suppress(Exception):
                chunks._response.close()
    if truncated and limit > len(_TAIL_MARKER):
        buffers[0][: len(_TAIL_MARKER)] = _TAIL_MARKER
    return (bytes(buffers[0]), bytes(buffers[1])) if demux else bytes(buffers[0])


def logs(container: Any, **kwargs: Any) -> bytes:
    def read() -> bytes:
        stream = container.logs(stream=True, follow=False, **kwargs)
        return bytes(collect([stream] if isinstance(stream, bytes) else stream))

    return with_deadline(read, 30)


def _timed_argv(cmd: str | list[str], seconds: int, shellless: bool) -> list[str]:
    # Match docker-py's string handling. Never interpolate caller input into sh.
    argv = shlex.split(cmd) if isinstance(cmd, str) else cmd
    timer = ["timeout", "-k", "5", str(seconds)]
    if shellless:
        # A service image can provide timeout without providing a shell.
        return [*timer, *argv]
    # Docker exec has its own process group. GNU timeout signals the group,
    # but BusyBox only signals its direct child. Keep a supervisor waiting so
    # even a pipeline child ignoring TERM cannot outlive the timeout. The
    # shell's wait returns the original command's status on normal completion.
    supervisor = 'trap "kill -KILL 0" TERM; exec "$@" & wait $!'
    return [*timer, "sh", "-c", supervisor, "sh", *argv]


def _wait_for_exit(api: Any, ident: str, starting: threading.Event) -> int:
    """Keep the caller's resource lock until Docker confirms the exec stopped."""
    delay = 0.05
    while True:
        # Snapshot this before the request. exec_start can finish while an
        # earlier inspection of the unstarted exec is still in flight.
        was_starting = starting.is_set()
        try:
            state = api.exec_inspect(ident)
        except (RequestConnectionError, RequestTimeout, APIError) as exc:
            if isinstance(exc, APIError) and not exc.is_server_error():
                raise
            # A transient daemon outage is not evidence that the writer exited.
            if delay == 0.05:
                logger.warning("Waiting for Docker to confirm command exit")
        else:
            if not state.get("Running"):
                code = state.get("ExitCode")
                if code is not None:
                    return int(code)
                # Between exec_create and exec_start an exec is also reported
                # as not running, but it does not yet have an exit status.
                if not was_starting:
                    raise FlowError("Docker did not report the command exit status.")
        time.sleep(delay)
        delay = min(delay * 2, 1)


def execute(
    container: Any,
    cmd: str | list[str],
    *,
    seconds: int = 120,
    limit: int = MAX_BYTES,
    demux: bool = False,
    shellless: bool = False,
    keep_tail: bool = False,
    **kwargs: Any,
) -> tuple[int, Any]:
    """Limit the process inside Docker, then verify exit even on read failure."""

    if not isinstance(container, Container):
        # Non-SDK adapters expose completed exec results, without an exec ID.
        if demux:
            kwargs["demux"] = True
        status, data = container.exec_run(cmd, **kwargs)
        return status, data
    if seconds <= 0:
        raise ValueError("Docker command timeout must be positive.")
    api = container.client.api
    argv = _timed_argv(cmd, seconds, shellless)
    gate = threading.Lock()
    cancelled = False
    starting = threading.Event()
    ident: str | None = None

    def run() -> Any:
        nonlocal ident
        created = api.exec_create(container.id, argv, **kwargs)["Id"]
        with gate:
            # A slow exec_create must never launch a command after the caller
            # has timed out and released the environment lock.
            if cancelled:
                return None
            ident = created
            starting.set()
        try:
            stream = api.exec_start(created, stream=True, demux=demux)
        finally:
            starting.clear()
        return collect(stream, demux=demux, limit=limit, keep_tail=keep_tail)

    try:
        # The in-container timeout fires first, so the caller gets its output
        # and exit status. The outer deadline only covers a stuck daemon.
        data = with_deadline(run, seconds + _GRACE)
    finally:
        with gate:
            cancelled = True
        if ident is not None:
            code = _wait_for_exit(api, ident, starting)
    return code, data
