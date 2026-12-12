"""Wall-time and byte limits for synchronous Docker and HTTP operations."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import suppress
from contextvars import ContextVar
from typing import Any, TypeVar

from docker.models.containers import Container

from oduflow.errors import BusyError, FlowError

T = TypeVar("T")
MAX_BYTES = 10_000_000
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
    chunks: Iterable[Any], *, demux: bool = False, limit: int = MAX_BYTES
) -> Any:
    """Stop reading at the cap. Never pass partial structured output as valid."""
    buffers = [bytearray(), bytearray()]
    remaining = limit
    try:
        for chunk in chunks:
            for index, part in enumerate(chunk if demux else (chunk,)):
                if not part:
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
    return (bytes(buffers[0]), bytes(buffers[1])) if demux else bytes(buffers[0])


def logs(container: Any, **kwargs: Any) -> bytes:
    def read() -> bytes:
        stream = container.logs(stream=True, follow=False, **kwargs)
        return bytes(collect([stream] if isinstance(stream, bytes) else stream))

    return with_deadline(read, 30)


def execute(
    container: Any,
    cmd: str | list[str],
    *,
    seconds: int = 120,
    limit: int = MAX_BYTES,
    demux: bool = False,
    **kwargs: Any,
) -> tuple[int, Any]:
    """Use the exec ID to retain exit status with streamed, demultiplexed output."""

    def run() -> tuple[int, Any]:
        api = container.client.api
        ident = api.exec_create(container.id, cmd, **kwargs)["Id"]
        stream = api.exec_start(ident, stream=True, demux=demux)
        data = collect(stream, demux=demux, limit=limit)
        code = api.exec_inspect(ident)["ExitCode"]
        if code is None:
            raise FlowError("Docker did not report the command exit status.")
        return int(code), data

    if not isinstance(container, Container):
        # Non-SDK adapters expose completed exec results, without an exec ID.
        if demux:
            kwargs["demux"] = True
        status, data = container.exec_run(cmd, **kwargs)
        return status, data
    return with_deadline(run, seconds)
