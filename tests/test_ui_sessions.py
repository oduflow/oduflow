"""The scope guard covers races and idle sessions independently of the relay."""

import asyncio

import pytest

from oduflow.ui_sessions import ScopedConnections


@pytest.mark.parametrize("validation_error", [False, True])
def test_revoked_during_handshake_does_not_enter_handler(validation_error):
    connections = ScopedConnections()
    messages = []

    async def scenario():
        def valid():
            if validation_error:
                raise OSError("registry unavailable")
            return False

        async def handler(*args):
            pytest.fail("an invalid session must not start an exec")

        async def receive():
            return {"type": "websocket.connect"}

        async def send(message):
            messages.append(message)

        await connections.run(
            handler,
            {"type": "websocket"},
            receive,
            send,
            team_dir="team",
            env="env",
            token="cookie",
            valid=valid,
        )

    asyncio.run(scenario())
    assert messages == [{"type": "websocket.close", "code": 1008}]
    assert not connections._connections


def test_new_link_connection_survives_notification_racing_with_rotate():
    connections = ScopedConnections()

    async def scenario():
        ready = asyncio.Event()
        received = asyncio.Queue()
        inbound = asyncio.Queue()
        active = True

        async def handler(scope, receive, send):
            await send({"type": "websocket.accept"})
            ready.set()
            while True:
                message = await receive()
                if message["type"] == "websocket.disconnect":
                    return
                await send({"type": "websocket.send", "text": message["text"]})

        async def send(message):
            await received.put(message)

        task = asyncio.create_task(
            connections.run(
                handler,
                {"type": "websocket"},
                inbound.get,
                send,
                team_dir="team",
                env="env",
                token="new-cookie",
                valid=lambda: active,
            )
        )
        await asyncio.wait_for(ready.wait(), 2)
        assert (await received.get())["type"] == "websocket.accept"
        # The write has happened, but its local notification runs after the
        # holder of the new link already connected. Do not close that visitor.
        connections.invalidate(
            "team", "env", valid=lambda cookie: cookie == "new-cookie"
        )
        await inbound.put({"type": "websocket.receive", "text": "still open"})
        assert await asyncio.wait_for(received.get(), 2) == {
            "type": "websocket.send",
            "text": "still open",
        }
        active = False
        connections.invalidate("team", "env")
        await asyncio.sleep(0)  # deliver the thread-safe invalidation callback
        await inbound.put({"type": "websocket.receive", "text": "must not pass"})
        assert await asyncio.wait_for(received.get(), 2) == {
            "type": "websocket.close",
            "code": 1008,
        }
        await asyncio.wait_for(task, 2)
        assert received.empty()
        assert not connections._connections

    asyncio.run(scenario())
