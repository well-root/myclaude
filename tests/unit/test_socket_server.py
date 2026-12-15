from __future__ import annotations

import asyncio
import json

import pytest

from myclaude.core.bus.commands import EventSubscriberResult
from myclaude.core.transport.ipc_broadcaster import (
    IpcEventBroadcaster,
)
from myclaude.core.transport.socket_server import (
    SocketServer,
    get_connection_writer,
)


@pytest.mark.asyncio
async def test_subscribe_uses_context_writer_and_disconnect_cleans(
    free_port: int,
) -> None:
    broadcaster = IpcEventBroadcaster()
    server = SocketServer(
        "127.0.0.1", free_port, broadcaster
    )

    async def subscribe_handler(params: dict):
        writer = get_connection_writer()
        sub_id = broadcaster.subscribe(
            writer, params["topics"]
        )
        return EventSubscriberResult(
            subscriber_id=sub_id
        )

    server.register("event.subscribe", subscribe_handler)
    addr = await server.start()
    assert addr == f"127.0.0.1:{free_port}"

    reader, writer = await asyncio.open_connection(
        "127.0.0.1", free_port
    )
    request = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "event.subscribe",
        "params": {"topics": ["run.*"]},
    }
    writer.write(
        (json.dumps(request) + "\n").encode()
    )
    await writer.drain()

    response_line = await asyncio.wait_for(
        reader.readline(), timeout=2.0
    )
    response = json.loads(response_line)
    assert "result" in response
    assert len(broadcaster.subscriptions) == 1

    writer.close()
    await writer.wait_closed()

    for _ in range(50):
        if not broadcaster.subscriptions:
            break
        await asyncio.sleep(0.02)

    assert broadcaster.subscriptions == []
    await server.stop()


async def test_approval_belongs_to_session_connection_and_ends_on_disconnect(free_port):
    from myclaude.core.app import coreAPP
    from myclaude.core.bus.events import PermissionRequestedEvent
    from myclaude.core.permissions.manager import PermissionManager
    from myclaude.core.transport.socket_client import IpcError, SocketClient
    from myclaude.core.transport.socket_server import get_connection_sessions

    app = coreAPP()
    permissions = app.permission_manager = PermissionManager(timeout_s=0)
    broadcaster = IpcEventBroadcaster()
    server = SocketServer("127.0.0.1", free_port, broadcaster)
    server.on_session_disconnect = permissions.cancel_session
    ready = asyncio.Event()

    async def attach(params):
        get_connection_sessions().add("s1")
        broadcaster.subscribe(get_connection_writer(), ["permission.*"], "session:s1")
        return {}

    async def emit(data):
        await broadcaster.handle(PermissionRequestedEvent(**data, run_id="r1"))

    async def received(event):
        if event["type"] == "permission.requested":
            ready.set()

    server.register("attach", attach)
    server.register("permission.respond", app.permission_respond_handler)
    await server.start()
    owner = SocketClient("127.0.0.1", free_port)
    other = SocketClient("127.0.0.1", free_port)
    owner.on_event(received)
    await owner.connect()
    await other.connect()
    loops = [asyncio.create_task(client.run_event_loop()) for client in (owner, other)]
    try:
        await owner.send_command("attach", {})
        pending = asyncio.create_task(permissions.check_and_wait("t1", "bash", {}, "s1", emit))
        await asyncio.wait_for(ready.wait(), timeout=2)
        with pytest.raises(IpcError):
            await other.send_command("permission.respond", {
                "tool_use_id": "t1", "decision": "allow_once"
            })
        assert not pending.done()
        await owner.close()
        allowed, _ = await asyncio.wait_for(pending, timeout=2)
        assert not allowed
        assert not permissions.pending and not broadcaster.subscriptions
    finally:
        await owner.close()
        await other.close()
        await server.stop()
        await asyncio.gather(*loops)


@pytest.mark.asyncio
async def test_invalid_json_returns_parse_error(
    free_port: int,
) -> None:
    server = SocketServer("127.0.0.1", free_port)
    await server.start()

    reader, writer = await asyncio.open_connection(
        "127.0.0.1", free_port
    )
    writer.write(b"not json\n")
    await writer.drain()

    line = await asyncio.wait_for(
        reader.readline(), timeout=2.0
    )
    response = json.loads(line)
    assert response["error"]["code"] == -32700

    writer.close()
    await writer.wait_closed()
    await server.stop()


async def test_replay_completed_run_does_not_keep_live_subscription(free_port, tmp_path, monkeypatch):
    from myclaude.core.app import coreAPP
    from myclaude.core.config import myclaudeconfig
    from myclaude.core.llm.types import LLMResponse
    from myclaude.core.runner import AgentRunner
    from myclaude.core.session import SessionManager, SessionStore
    from myclaude.core.transport.socket_client import SocketClient

    class Provider:
        async def chat(self, **kwargs):
            return LLMResponse("end_turn", text="ok")

    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    app = coreAPP()
    app.config = myclaudeconfig()
    app.broadcaster = IpcEventBroadcaster()
    app.bus.subscribe(app.broadcaster.handle)
    app.sessions = SessionManager(
        SessionStore(tmp_path / ".myclaude" / "sessions"),
        lambda: AgentRunner(app.config, bus=app.bus, provider=Provider()),
        app.bus,
    )
    server = SocketServer("127.0.0.1", free_port, app.broadcaster)
    server.register("session.create", app.session_create_handler)
    server.register("session.send_message", app.session_send_handler)
    server.register("event.subscribe", app.subscribe_handler)
    await server.start()
    client = SocketClient("127.0.0.1", free_port)
    await client.connect()
    listen = asyncio.create_task(client.run_event_loop())
    try:
        sid = (await client.send_command("session.create", {}))["session_id"]
        result = await client.send_command("session.send_message", {
            "session_id": sid, "content": "demo"
        })
        rid = result["run_id"]
        replay = await client.send_command("event.subscribe", {
            "scope": f"run:{rid}", "replay_from_run": rid, "topic": ["run.started"]
        })
        assert replay["replayed_count"] == 1
        assert replay["subscriber_id"] is None
        assert app.broadcaster.subscriptions == []
    finally:
        await client.close()
        await listen
        await server.stop()
