"""Close live scoped WebSockets when their browser session loses access."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable

from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Also catches cookie expiry and registry changes made by another process.
RECHECK_SECONDS = 1.0


class ScopedConnections:
    """Local wakeups supplement validation against the persistent registry.

    Share routes run in worker threads; each connection belongs to its own
    event loop. No sockets or process identities are shared between visitors.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connections: dict[
            asyncio.Event, tuple[str, str, str, asyncio.AbstractEventLoop]
        ] = {}

    def invalidate(
        self,
        team_dir: str,
        env: str,
        token: str | None = None,
        *,
        valid: Callable[[str], bool] | None = None,
    ) -> None:
        with self._lock:
            for event, (directory, name, cookie, loop) in self._connections.items():
                if (
                    directory == team_dir
                    and name == env
                    and (token is None or token == cookie)
                ):
                    # A new-link connection may have opened between the
                    # registry write and this notification. Keep it alive.
                    if valid is not None and valid(cookie):
                        continue
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(event.set)

    async def run(
        self,
        app: ASGIApp,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        team_dir: str,
        env: str,
        token: str,
        valid: Callable[[], bool],
    ) -> None:
        invalidated = asyncio.Event()
        with self._lock:
            self._connections[invalidated] = (
                team_dir,
                env,
                token,
                asyncio.get_running_loop(),
            )
        closed = False
        send_lock = asyncio.Lock()

        async def guarded_send(message: Message) -> None:
            nonlocal closed
            async with send_lock:
                if closed or invalidated.is_set():
                    return
                if message["type"] == "websocket.close":
                    closed = True
                await send(message)

        async def guarded_receive() -> Message:
            message = await receive()
            if invalidated.is_set():
                return {"type": "websocket.disconnect", "code": 1008}
            return message

        async def watch() -> None:
            while not invalidated.is_set():
                # Register BEFORE checking: an overlapping revoke cannot slip
                # between the handshake and registration. Fail closed on errors.
                try:
                    allowed = await run_in_threadpool(valid)
                except Exception:
                    allowed = False
                if not allowed:
                    invalidated.set()
                    return
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(invalidated.wait(), RECHECK_SECONDS)

        async def serve() -> None:
            # An invalidation while the handshake was being authenticated must
            # not start another exec. The watch below also covers idle sessions.
            try:
                allowed = await run_in_threadpool(valid)
            except Exception:
                allowed = False
            if not allowed or invalidated.is_set():
                invalidated.set()
                return
            await app(scope, guarded_receive, guarded_send)

        handler = asyncio.create_task(serve())
        watcher = asyncio.create_task(watch())
        try:
            await asyncio.wait({handler, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if invalidated.is_set():
                async with send_lock:
                    if not closed:
                        closed = True
                        await send({"type": "websocket.close", "code": 1008})
            if handler.done():
                await handler
        finally:
            # Cancelling the handler enters its exec cleanup, including an exec
            # which is still starting. Never kill all processes of the env uid:
            # operator sessions use that uid too.
            handler.cancel()
            watcher.cancel()
            with self._lock:
                self._connections.pop(invalidated, None)
            # Keep the caller's cancellation intact. gather() can replace it
            # with a child's bare CancelledError, breaking anyio cancel scopes
            # (including Starlette's disconnect handling).
            await asyncio.wait({handler, watcher})
            for task in (handler, watcher):
                if not task.cancelled():
                    task.exception()
