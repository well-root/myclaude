import asyncio
from types import SimpleNamespace

import pytest

from myclaude.core.app import coreAPP
from myclaude.core.bus.events import RunFinishedEvent, RunStartedEvent
from myclaude.core.config import myclaudeconfig
from myclaude.core.context import ExecutionContext
from myclaude.core.events import EventBus
from myclaude.core.llm.types import LLMResponse, ToolCallBlock
from myclaude.core.permissions import PermissionManager
from myclaude.core.runner import AgentRunner
from myclaude.core.session import SessionManager, SessionStore
from myclaude.core.tools import ToolRegistry, ToolResult, invoke_tool
from myclaude.core.tools.builtin import ReadFileTool, WriteFileTool
from myclaude.core.transport.ipc_broadcaster import IpcEventBroadcaster
from myclaude.core.transport.socket_client import IpcError, SocketClient
from myclaude.core.transport.socket_server import SocketServer, get_connection_sessions


@pytest.fixture
async def daemon(free_port, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    env = SimpleNamespace(started=asyncio.Event(), resume=asyncio.Event(), steps=[], events=[])

    class Provider:
        async def chat(self, *, step, messages, **kwargs):
            env.steps.append(step)
            if step == 1 and messages[-1]["content"] == "pause":
                env.started.set()
                await env.resume.wait()
                return LLMResponse("tool_use", text="partial", tool_calls=[
                    ToolCallBlock("write", "write_file", {"path": "late.txt", "content": "late"})
                ])
            return LLMResponse("end_turn", text="ok")

    async def collect(event):
        env.events.append(event)
        if event.type == "session.created":
            env.owner = get_connection_sessions()

    app = env.app = coreAPP()
    app.config = myclaudeconfig()
    app.permission_manager = PermissionManager(timeout_s=2)
    app.broadcaster = IpcEventBroadcaster()
    app.bus.subscribe(collect)
    app.bus.subscribe(app.broadcaster.handle)
    env.store = SessionStore(tmp_path / ".myclaude/sessions")
    app.sessions = SessionManager(
        env.store, lambda: AgentRunner(app.config, bus=app.bus, provider=Provider(),
                                       task_registry=app.task_registry), app.bus,
    )
    server = SocketServer("127.0.0.1", free_port, app.broadcaster)
    server.on_session_disconnect = app.disconnect_session
    env.server = server
    for method, handler in {
        "session.create": app.session_create_handler, "session.close": app.session_close_handler,
        "session.send_message": app.session_send_handler, "session.get_history": app.session_history_handler,
        "session.compact": app.session_compact_handler, "event.subscribe": app.subscribe_handler,
        "permission.respond": app.permission_respond_handler, "agent.run": app.agent_run_handler,
    }.items():
        server.register(method, handler)
    await server.start()
    env.a, env.b = [SocketClient("127.0.0.1", free_port) for _ in range(2)]
    await env.a.connect()
    await env.b.connect()
    listeners = [asyncio.create_task(c.run_event_loop()) for c in (env.a, env.b)]
    try:
        yield env
    finally:
        env.resume.set()
        await env.a.close()
        await env.b.close()
        await asyncio.gather(*listeners)
        await server.stop()
        await app.task_registry.cancel_all()


async def test_closed_session_is_read_only_for_owner_only(daemon):
    a, b = daemon.a, daemon.b
    sid = (await a.send_command("session.create", {}))["session_id"]
    params = {"session_id": sid}
    run = await a.send_command("session.send_message", {**params, "content": "hello"})
    await a.send_command("session.close", params)
    history = await a.send_command("session.get_history", params)
    assert history["messages"][0]["content"] == "hello"
    replay = {"scope": f"session:{sid}", "topic": ["run.started"], "replay_from_run": run["run_id"]}
    result = await a.send_command("event.subscribe", replay)
    assert result["replayed_count"] == 1 and result["subscriber_id"] is None
    for method, args in [("session.get_history", params), ("event.subscribe", replay)]:
        with pytest.raises(IpcError):
            await b.send_command(method, args)
    for method in ("session.send_message", "session.compact"):
        with pytest.raises(IpcError, match="closed"):
            await a.send_command(method, {**params, "content": "late"})
    await a.send_command("session.close", params)
    assert sum(e.type == "session.closed" for e in daemon.events) == 1


def background(app, sid):
    task = asyncio.create_task(asyncio.Event().wait())
    app.task_registry.register("child", task, ExecutionContext("child", "task", 1), session_id=sid)
    return task


@pytest.mark.parametrize("mode", ["chat", "one_shot"])
async def test_closure_cleans_only_that_sessions_approvals_and_children(daemon, mode):
    app, a = daemon.app, daemon.a
    sid = (await a.send_command("session.create", {"mode": mode}))["session_id"]
    other = (await a.send_command("session.create", {}))["session_id"]
    task, survivor = background(app, sid), background(app, other)
    ready = asyncio.Event()

    async def emit(event):
        ready.set()

    pending = asyncio.create_task(app.permission_manager.check_and_wait("p", "bash", {}, sid, emit))
    await asyncio.wait_for(ready.wait(), 2)
    try:
        if mode == "chat":
            await a.send_command("session.close", {"session_id": sid})
        else:
            await a.send_command("session.send_message", {"session_id": sid, "content": "hi"})
        with pytest.raises(IpcError):
            await a.send_command("permission.respond", {"tool_use_id": "p", "decision": "always_allow"})
        assert not (await pending)[0]
        assert task.cancelled() and app.task_registry.get("child", session_id=sid) is None
        assert not survivor.done() and app.task_registry.get("child", session_id=other)
    finally:
        app.permission_manager.cancel_session(sid)
        await pending


async def test_invalid_or_duplicate_answer_cannot_consume_an_approval(daemon):
    a, manager = daemon.a, daemon.app.permission_manager
    sid = (await a.send_command("session.create", {}))["session_id"]
    ready, release = asyncio.Event(), asyncio.Event()

    async def emit(event):
        ready.set()
        await release.wait()

    pending = asyncio.create_task(manager.check_and_wait("p", "bash", {}, sid, emit))
    await asyncio.wait_for(ready.wait(), 2)
    reply = {"tool_use_id": "p", "decision": "allow_once"}
    try:
        with pytest.raises(IpcError):
            await a.send_command("permission.respond", {**reply, "decision": "typo"})
        assert (await a.send_command("permission.respond", reply))["ok"]
        with pytest.raises(IpcError):
            await a.send_command("permission.respond", reply)
    finally:
        release.set()
        result = await pending
    assert result == (True, "allow_once")


async def test_run_scope_ignores_foreign_events_and_foreign_completion(daemon):
    a, app = daemon.a, daemon.app
    seen = asyncio.Queue()
    a.on_event(seen.put)
    run = await a.send_command("agent.run", {"goal": "pause", "event_topics": ["run.*"]})
    await asyncio.wait_for(daemon.started.wait(), 2)
    started = await asyncio.wait_for(seen.get(), 2)
    rid = run["run_id"]
    assert started["run_id"] == rid
    await app.broadcaster.handle(RunStartedEvent(session_id="foreign", run_id=rid, goal="wrong", ts="t"))
    await app.broadcaster.handle(RunFinishedEvent(
        session_id="foreign", run_id=rid, status="success", steps=1, ts="t"
    ))
    daemon.resume.set()
    finished = await asyncio.wait_for(seen.get(), 2)
    assert (finished["type"], finished["session_id"]) == ("run.finished", started["session_id"])


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_disconnect_releases_owner_only_and_preserves_disk_history(daemon):
    a, b, app = daemon.a, daemon.b, daemon.app
    other = (await b.send_command("session.create", {}))["session_id"]
    sid = (await a.send_command("session.create", {}))["session_id"]
    owned = daemon.owner
    await a.send_command("session.send_message", {"session_id": sid, "content": "saved"})
    child, survivor = background(app, sid), background(app, other)
    await a.close()
    await wait_until(lambda: len(daemon.server.active_writers) == 1)
    assert owned == set()
    await wait_until(lambda: child.cancelled() and daemon.store.read_meta(sid).status == "closed")
    assert daemon.store.read_messages(sid)[0]["content"] == "saved"
    assert sid not in app.sessions._sessions and sid not in app.sessions._locks
    assert not survivor.done()
    assert (await b.send_command("session.get_history", {"session_id": other}))["messages"] == []
    with pytest.raises(IpcError):
        await b.send_command("session.get_history", {"session_id": sid})


async def test_disconnect_during_model_call_saves_result_without_running_tool(daemon, tmp_path):
    a, app = daemon.a, daemon.app
    await a.send_command("agent.run", {"goal": "pause", "event_topics": ["run.*"]})
    await asyncio.wait_for(daemon.started.wait(), 2)
    sid = next(e.session_id for e in daemon.events if e.type == "run.started")
    await a.close()
    await wait_until(lambda: len(daemon.server.active_writers) == 1)
    daemon.resume.set()
    await wait_until(lambda: not app.running_runs)
    assert not (tmp_path / "late.txt").exists()
    assert daemon.steps == [1]
    assert not any(e.type == "tool.call_started" for e in daemon.events)
    history = daemon.store.read_messages(sid)
    assert history[1]["content"][0]["text"] == "partial"
    assert history[2]["content"][0]["is_error"]
    assert daemon.store.read_meta(sid).status == "closed"
    assert sum(e.type == "session.closed" for e in daemon.events) == 1
    await wait_until(lambda: sid not in app.sessions._sessions)


async def test_stop_during_approval_notification_prevents_execution(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manager, bus, registry = PermissionManager(timeout_s=1), EventBus(), ToolRegistry()
    registry.register(WriteFileTool())

    async def notify(event):
        if event.type == "permission.requested":
            manager.respond(event.tool_use_id, "allow_once")
        if event.type == "permission.granted":
            registry.stop_requested.set()

    bus.subscribe(notify)
    call = ToolCallBlock("t", "write_file", {"path": "late.txt", "content": "late"})
    result = await invoke_tool(registry, call, bus, "run", permission_manager=manager)
    assert result.error_type == "cancelled"
    assert not (tmp_path / "late.txt").exists()


async def test_disconnect_between_attempts_prevents_retry():
    registry = ToolRegistry()
    calls = []

    class InterruptedRead(ReadFileTool):
        async def invoke(self, params):
            calls.append(params["path"])
            registry.stop_requested.set()
            return ToolResult("busy", is_error=True, error_type="transient_error")

    registry.register(InterruptedRead())
    call = ToolCallBlock("t", "read_file", {"path": "info.txt"})
    result = await invoke_tool(registry, call, EventBus(), "run")
    assert calls == ["info.txt"] and result.error_type == "cancelled"
