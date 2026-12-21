import asyncio
from pathlib import Path

import pytest

from myclaude.core.app import coreAPP
from myclaude.core.config import myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.types import LLMResponse
from myclaude.core.permissions import PermissionManager
from myclaude.core.runner import AgentRunner
from myclaude.core.session import SessionManager, SessionStore
from myclaude.core.transport.socket_client import IpcError, SocketClient
from myclaude.core.transport.socket_server import SocketServer
from myclaude.core.workspace import Workspace


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("HOME","USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.delenv("MYCLAUDE_CONFIG", raising=False)
    return tmp_path


async def test_cancel_is_owned_and_next_turn_survives(home, free_port):
    app = coreAPP()
    started = asyncio.Event()
    outcomes = []

    class Provider:
        async def chat(self, **kw):
            if not started.is_set():
                started.set()
                await asyncio.sleep(20)
            return LLMResponse("end_turn", text="recovered")

    async def observe(event):
        if event.type == "run.finished":
            outcomes.append(event.reason)

    app.bus.subscribe(observe)
    app.sessions = SessionManager(SessionStore(home/"sessions"),
        lambda: AgentRunner(myclaudeconfig(), provider=Provider(), bus=app.bus), app.bus)
    server = SocketServer("127.0.0.1", free_port)
    server.register("session.create", app.session_create_handler)
    server.register("session.send_message", app.session_send_handler)
    server.register("run.cancel", app.cancel_handler)
    await server.start()
    a,b = [SocketClient("127.0.0.1", free_port) for _ in range(2)]
    await a.connect()
    await b.connect()
    tasks = [asyncio.create_task(c.run_event_loop()) for c in (a,b)]
    try:
        async with asyncio.timeout(5):
            sid = (await a.send_command("session.create", {}))["session_id"]
            params = {"session_id":sid}
            turn = asyncio.create_task(a.send_command("session.send_message", {**params, "content":"wait"}))
            await started.wait()
            with pytest.raises(IpcError):
                await b.send_command("run.cancel", params)
            with pytest.raises(IpcError):
                await a.send_command("run.cancel", {**params,"run_id":"stale"})
            assert (await a.send_command("run.cancel", params))["cancelled"]
            await turn
            assert not (await a.send_command("run.cancel", params))["cancelled"]
            await a.send_command("session.send_message", {**params, "content":"again"})
            assert outcomes == ["cancelled",None]
            assert "recovered" in str(await app.sessions.get_history(sid))
    finally:
        await a.close()
        await b.close()
        await asyncio.gather(*tasks)
        await server.stop()


async def test_restore_only_current_project_and_preserve_history(home):
    store = SessionStore(home/"sessions")
    manager = SessionManager(store, lambda: None, EventBus())
    a = await manager.create("chat")
    store.append_message(a.id, "user", "earlier message")
    store.append_note(a.id, "note","old")
    await manager.close(a.id)
    fork = await manager.create("chat")
    other = home/"other"
    other.mkdir()
    assert store.list_chats(Workspace(other)) == []
    assert store.list_chats(Workspace())[0].id == a.id
    for invalid in ("../bad", fork.id, "sess-000000000000"):
        with pytest.raises(ValueError):
            store.restore_chat(Workspace(), invalid, fork.id)
    with pytest.raises(ValueError):
        store.restore_chat(Workspace(other), a.id, fork.id)
    store.restore_chat(Workspace(), a.id, fork.id)
    assert store.read_messages(fork.id)[0]["content"] == "earlier message"
    assert "note" in store.read_notes(fork.id)
    store.append_message(fork.id, "user", "later")
    assert len(store.read_messages(a.id)) == 1
    with pytest.raises(ValueError):
        store.restore_chat(Workspace(), a.id, fork.id)


def test_permission_editor_refreshes_live_daemon_and_is_project_scoped(home):
    path = home / "policy.toml"
    live, editor = [PermissionManager(policy_file=path) for _ in range(2)]
    here = Workspace()
    (home/"sub").mkdir()
    assert live.evaluate("bash", {}) == "ask"
    editor.update_policy(here, "bash", "allow")
    assert live.evaluate("bash", {}) == "allow"
    assert live.evaluate("bash", {}, workspace=Workspace(home/"sub")) == "ask"
    editor.update_policy(here, "bash", "deny")
    assert live.evaluate("bash", {}) == "deny"
    editor.update_policy(here, "bash", "revoke")
    assert live.evaluate("bash", {}) == "ask"
    assert "bash" not in live.list_policy(here)


async def test_renaming_archived_chat_stays_in_its_project(home):
    store = SessionStore(home/"sessions")
    sm = SessionManager(store, lambda: None, EventBus())
    s = await sm.create("chat")
    store.append_message(s.id, "user", "hello")
    with pytest.raises(ValueError):
        store.rename_chat(Workspace(), s.id, "too early")
    await sm.close(s.id)
    store.rename_chat(Workspace(), s.id, "project notes")
    assert store.list_chats(Workspace())[0].title == "project notes"


async def test_history_respects_jsonl_boundaries_and_rejects_linked_notes(home):
    store = SessionStore(home / "sessions")
    manager = SessionManager(store, lambda: None, EventBus())
    old = await manager.create("chat")
    body = "before\u2028after"
    store.append_message(old.id, "user", body)
    with (store.session_dir(old.id) / "thread.jsonl").open("ab") as stream:
        stream.write(b"\xff\n[]\n")
    store.append_message(old.id, "assistant", "reply")
    await manager.close(old.id)
    assert [m["content"] for m in store.read_messages(old.id)] == [body, "reply"]
    other = home / "unrelated.txt"
    other.write_text("unrelated")
    (store.session_dir(old.id) / "notes.md").hardlink_to(other)
    target = await manager.create("chat")
    with pytest.raises(ValueError):
        store.restore_chat(Workspace(), old.id, target.id)
    assert store.read_messages(target.id) == []


async def test_cancel_while_approval_pending_preserves_history(home):
    from myclaude.core.llm.types import ToolCallBlock

    bus = EventBus()
    ready = asyncio.Event()
    permissions = PermissionManager(timeout_s=0)

    async def capture(event):
        if event.type == "permission.requested":
            ready.set()

    class Provider:
        async def chat(self, *, run_id, **kwargs):
            if run_id == "first":
                return LLMResponse("tool_use", [ToolCallBlock("t", "write_file", {"path":"blocked","content":"x"})])
            return LLMResponse("end_turn", text="ok")

    bus.subscribe(capture)
    manager = SessionManager(SessionStore(home/"sessions"),lambda:AgentRunner(
        myclaudeconfig(), provider=Provider(), bus=bus, permission_manager=permissions),bus)
    s = await manager.create("chat")
    turn = asyncio.create_task(manager.seed_message(s.id,"write",run_id="first"))
    await asyncio.wait_for(ready.wait(), 3)
    assert manager.cancel_run(s.id) == "first"
    await asyncio.wait_for(turn, 3)
    assert not permissions.pending and not (home/"blocked").exists()
    await manager.seed_message(s.id,"new turn",run_id="second")
    assert "new turn" in str(await manager.get_history(s.id))


async def test_session_usage_requires_owner_and_reports_current_run(home, free_port):
    from myclaude.core.llm.types import UsageStats
    app = coreAPP()
    app.config = myclaudeconfig()

    class Provider:
        async def chat(self, **kw):
            return LLMResponse("end_turn", text="ok", usage=UsageStats(5, 2))

    app.sessions = SessionManager(SessionStore(home/"sessions"),
        lambda: AgentRunner(app.config, provider=Provider()), app.bus)
    server = SocketServer("127.0.0.1", free_port)
    server.register("session.create", app.session_create_handler)
    server.register("session.send_message", app.session_send_handler)
    server.register("session.usage", app.usage_handler)
    await server.start()
    a,b = [SocketClient("127.0.0.1", free_port) for _ in range(2)]
    await a.connect()
    await b.connect()
    tasks = [asyncio.create_task(c.run_event_loop()) for c in (a,b)]
    try:
        sid = (await a.send_command("session.create", {}))["session_id"]
        params = {"session_id":sid}
        for i in range(2):
            await a.send_command("session.send_message", {**params,"content":str(i)})
        with pytest.raises(IpcError):
            await b.send_command("session.usage",params)
        usage = await a.send_command("session.usage",params)
        assert usage["usage"]["tokens"] == 14 and usage["turn"]["tokens"] == 7
        from myclaude.cli.commands.projects import format_usage

        report = format_usage(usage)
        assert "Turn: 7 tokens" in report and "Session: 14 tokens" in report
        assert "not configured" in report
        usage["budget"].update(input_per_million=1, output_per_million=2,
                               max_tokens_per_run=25, max_cost_per_session=1)
        usage["usage"]["cost"] = 0.000018
        report = format_usage(usage)
        assert "7 / 25 tokens" in report and "0.000018 / 1" in report
    finally:
        await a.close()
        await b.close()
        await asyncio.gather(*tasks)
        await server.stop()


async def test_interactive_stop_without_disconnecting(home, free_port, monkeypatch):
    from myclaude.cli.commands import chat
    from myclaude.core.transport.ipc_broadcaster import IpcEventBroadcaster
    app = coreAPP()
    app.config = myclaudeconfig(port=free_port)
    app.broadcaster = IpcEventBroadcaster()
    started, stopped = asyncio.Event(), asyncio.Event()
    results = []

    class Provider:
        async def chat(self, **kw):
            if not started.is_set():
                started.set()
                await asyncio.Event().wait()
            return LLMResponse("end_turn", text="second")

    async def observe(e):
        if e.type == "run.finished":
            results.append((e.session_id,e.reason))
        if e.type == "session.waiting_for_input":
            stopped.set()

    app.bus.subscribe(observe)
    app.bus.subscribe(app.broadcaster.handle)
    app.sessions = SessionManager(SessionStore(home/"sessions"),
        lambda: AgentRunner(app.config,bus=app.bus,provider=Provider()), app.bus)
    server = SocketServer("127.0.0.1",free_port,app.broadcaster)
    server.on_session_disconnect = app.disconnect_session
    for name, handler in {"core.ping":app.ping_handler,"session.create":app.session_create_handler,
        "session.send_message":app.session_send_handler,"session.close":app.session_close_handler,
        "run.cancel":app.cancel_handler,"event.subscribe":app.subscribe_handler}.items():
        server.register(name,handler)
    await server.start()
    commands = iter(["first","/stop","again","eof"])

    async def read(prompt):
        line = next(commands)
        if line == "/stop":
            await started.wait()
        if line in ("again","eof"):
            await stopped.wait()
            stopped.clear()
            await asyncio.sleep(.04)
        if line == "eof":
            raise EOFError
        return line

    monkeypatch.setattr(chat,"_readline",read)
    monkeypatch.setattr(chat.sys.stdin,"isatty",lambda:True)
    try:
        assert await asyncio.wait_for(chat._chat_async(app.config), 5) == 0
        assert len(results) == 2
        assert results == [(results[0][0],"cancelled"),(results[0][0],None)]
    finally:
        await server.stop()
