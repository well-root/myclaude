from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from myclaude.core.app import coreAPP
from myclaude.core.config import myclaudeconfig
from myclaude.core.llm.types import LLMResponse, ToolCallBlock
from myclaude.core.runner import AgentRunner
from myclaude.core.session import SessionManager, SessionStore
from myclaude.core.transport.ipc_broadcaster import IpcEventBroadcaster
from myclaude.core.transport.socket_client import IpcError, SocketClient
from myclaude.core.transport.socket_server import SocketServer
from myclaude.core.workspace import Workspace


@pytest.fixture
async def clients(free_port, tmp_path, monkeypatch):
    home, daemon, other = (tmp_path / name for name in ("home", "daemon", "other"))
    for path in (home, daemon, other):
        path.mkdir()
        (path / "name.txt").write_text(path.name, encoding="utf-8")
    monkeypatch.chdir(daemon)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("MYCLAUDE_WORKSPACE_ROOTS", str(other))
    monkeypatch.delenv("MYCLAUDE_CONFIG", raising=False)

    class Provider:
        async def chat(self, *, step, messages, **kwargs):
            if step == 1:
                return LLMResponse("tool_use", tool_calls=[
                    ToolCallBlock("read", "read_file", {"path": "name.txt"})
                ])
            return LLMResponse("end_turn", text=messages[-1]["content"][0]["content"])

    app = coreAPP()
    app.config = myclaudeconfig()
    app.broadcaster = IpcEventBroadcaster()
    app.bus.subscribe(app.broadcaster.handle)
    app.sessions = SessionManager(
        SessionStore(tmp_path / "sessions"),
        lambda: AgentRunner(app.config, bus=app.bus, provider=Provider()),
        app.bus,
    )
    server = SocketServer("127.0.0.1", free_port, app.broadcaster)
    server.register("core.ping", app.ping_handler)
    server.register("session.create", app.session_create_handler)
    server.register("session.send_message", app.session_send_handler)
    server.register("session.get_history", app.session_history_handler)
    server.register("session.close", app.session_close_handler)
    server.register("session.compact", app.session_compact_handler)
    server.register("agent.run", app.agent_run_handler)
    await server.start()
    connections = [SocketClient("127.0.0.1", free_port) for _ in range(2)]
    for client in connections:
        await client.connect()
    listeners = [asyncio.create_task(client.run_event_loop()) for client in connections]
    try:
        yield connections
    finally:
        for client in connections:
            await client.close()
        await asyncio.gather(*listeners)
        await server.stop()


async def test_rpc_binds_both_entrypoints_and_rejects_foreign_sessions(clients, tmp_path):
    a, b = clients
    other = str(tmp_path / "other")
    assert (await a.send_command("core.ping", {}))["supports_workspace"] is True
    legacy = await a.send_command("session.create", {})
    assert Path(legacy["workspace_root"]) == Path.cwd()
    created = await b.send_workspace_command("session.create", {}, Workspace(Path(other)))
    assert Path(created["workspace_root"]) == Path(other)
    target = {"session_id": created["session_id"]}
    for method in ("send_message", "get_history", "compact", "close"):
        with pytest.raises(IpcError, match="session"):
            await a.send_command("session." + method, {**target, "content": "test"})
    await b.send_command("session.send_message", {**target, "content": "read"})
    history = await b.send_command("session.get_history", target)
    assert history["messages"][-1]["content"][0]["text"] == "other"

    events = asyncio.Queue()
    a.on_event(events.put)
    run = await a.send_workspace_command(
        "agent.run", {"goal": "read", "event_topics": ["tool.call_finished"]}, Workspace(Path(other))
    )
    assert Path(run["workspace_root"]) == Path(other)
    event = await asyncio.wait_for(events.get(), 3)
    assert event["run_id"] == run["run_id"] and event["output"] == "other"


async def test_invalid_root_or_config_does_not_create_session_or_stop_daemon(clients, tmp_path):
    a, _ = clients
    other = tmp_path / "other"
    (other / ".myclaude").mkdir()
    (other / ".myclaude/config.toml").write_text("[agent]\nmax_steps = -1", encoding="utf-8")
    for method in ("session.create", "agent.run"):
        for root in (str(tmp_path / "home"), "relative", str(other)):
            with pytest.raises(IpcError) as error:
                await a.send_command(method, {"workspace_root": root, "goal": "check"})
            assert error.value.code == -32602
    assert not list((tmp_path / "sessions").iterdir())
    assert (await a.send_command("session.create", {}))["status"] == "active"


async def test_legacy_core_cannot_run_a_task_in_the_wrong_directory(free_port):
    calls = []

    async def legacy_ping(params):
        return {"server_version": "0.1.0"}

    async def run(params):
        calls.append(params)
        return {"run_id": "unexpected"}

    server = SocketServer("127.0.0.1", free_port)
    server.register("core.ping", legacy_ping)
    server.register("agent.run", run)
    await server.start()
    client = SocketClient("127.0.0.1", free_port)
    await client.connect()
    listener = asyncio.create_task(client.run_event_loop())
    try:
        with pytest.raises(IpcError, match="Restart"):
            await client.send_workspace_command("agent.run", {"goal": "demo"})
        assert not calls
    finally:
        await client.close()
        await listener
        await server.stop()
