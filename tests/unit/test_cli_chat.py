import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

from myclaude.cli.commands import chat
from myclaude.core.app import coreAPP
from myclaude.core.config import myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.permissions import PermissionManager
from myclaude.core.session import SessionManager, SessionStore
from myclaude.core.tools import ToolRegistry, invoke_tool
from myclaude.core.tools.builtin import WriteFileTool
from myclaude.core.transport.ipc_broadcaster import IpcEventBroadcaster
from myclaude.core.transport.socket_server import SocketServer


@pytest.fixture
async def console(tmp_path, free_port, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.delenv("MYCLAUDE_CONFIG", raising=False)
    app = coreAPP()
    app.config = myclaudeconfig(port=free_port)
    app.permission_manager = PermissionManager(timeout_s=1)
    app.broadcaster = IpcEventBroadcaster()
    app.bus.subscribe(app.broadcaster.handle)
    app.sessions = SessionManager(SessionStore(tmp_path / "sessions"), lambda: None, app.bus)
    tools = ToolRegistry()
    tools.register(WriteFileTool())
    state = SimpleNamespace(messages=[], decisions=[], config=app.config,
                            permissions=app.permission_manager, finished=asyncio.Event())

    async def send(params):
        content = params["content"]
        state.messages.append(content)
        if content == "write":
            bus = EventBus(parent=app.bus, session_id=params["session_id"])
            await asyncio.gather(*(
                invoke_tool(tools, ToolCallBlock(name, "write_file", {"path": name, "content": "ok"}),
                            bus, "run", permission_manager=app.permission_manager,
                            session_id=params["session_id"])
                for name in ["first.txt", "second.txt"]
            ))
        state.finished.set()
        return {"run_id": "run"}

    async def answer(params):
        result = await app.permission_respond_handler(params)
        state.decisions.append((params["tool_use_id"], params["decision"]))
        return result

    server = state.server = SocketServer(app.config.host, free_port, app.broadcaster)
    server.on_session_disconnect = app.disconnect_session
    for name, handler in {
        "core.ping": app.ping_handler, "session.create": app.session_create_handler,
        "event.subscribe": app.subscribe_handler, "session.send_message": send,
        "permission.respond": answer, "session.close": app.session_close_handler,
    }.items():
        server.register(name, handler)
    await server.start()
    try:
        yield state
    finally:
        await server.stop()
        if server.task:
            await asyncio.wait_for(asyncio.gather(*server.task, return_exceptions=True), 3)


def supply(monkeypatch, *lines):
    inputs = iter(lines)

    async def read(prompt):
        line = next(inputs, None)
        if line is None:
            raise EOFError
        if callable(line):
            return await line()
        return line

    monkeypatch.setattr(chat, "_readline", read)


async def test_approval_during_send_is_fifo_and_never_sent_as_chat(console, tmp_path, monkeypatch, capsys):
    supply(monkeypatch, "write", "invalid", "y", "n", "continue")
    assert await asyncio.wait_for(chat._chat_async(console.config), 5) == 0
    assert console.decisions == [("first.txt", "allow_once"), ("second.txt", "deny_once")]
    assert console.messages == ["write", "continue"]
    assert (tmp_path / "first.txt").read_text() == "ok"
    assert not (tmp_path / "second.txt").exists()
    output = capsys.readouterr().out
    assert output.index("first.txt") < output.index("second.txt")


async def test_compact_is_an_rpc_and_the_chat_continues(console, monkeypatch, capsys):
    requests = []

    async def compact(params):
        requests.append(params)
        return {"summary_tokens": 5, "saved_tokens": 123}

    console.server.register("session.compact", compact)
    monkeypatch.setattr(chat.sys.stdin, "isatty", lambda: False)
    supply(monkeypatch, "first", "/compact keep open tasks", "next")
    assert await asyncio.wait_for(chat._chat_async(console.config), 5) == 0
    assert console.messages == ["first", "next"]
    assert len(requests) == 1 and requests[0]["session_id"]
    assert requests[0]["focus"] == "keep open tasks"
    assert "123" in capsys.readouterr().out


async def test_expired_approval_does_not_become_a_message(console, monkeypatch):
    console.permissions.timeout_s = 0.2

    async def late_reply():
        await console.finished.wait()
        await asyncio.sleep(0.05)
        return "a"

    supply(monkeypatch, "write", late_reply, "continue")
    assert await asyncio.wait_for(chat._chat_async(console.config), 4) == 0
    assert not console.decisions
    assert console.messages == ["write", "continue"]


async def test_eof_while_waiting_releases_approvals_without_timeout(console, monkeypatch):
    console.permissions.timeout_s = 0
    supply(monkeypatch, "write")
    assert await asyncio.wait_for(chat._chat_async(console.config), 2) == 0
    await asyncio.wait_for(console.finished.wait(), 2)
    assert not console.permissions.pending
    assert not console.decisions


async def test_disconnect_while_reading_exits_without_waiting_for_enter(console, monkeypatch):
    async def disconnect():
        for writer in list(console.server.active_writers):
            writer.close()
        await asyncio.Event().wait()

    supply(monkeypatch, disconnect)
    assert await asyncio.wait_for(chat._chat_async(console.config), 2) == 1


async def test_cli_import_does_not_load_model_sdk():
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-c",
        "import sys, myclaude.cli.main; assert 'anthropic' not in sys.modules",
        stderr=asyncio.subprocess.PIPE,
    )
    _, errors = await proc.communicate()
    assert proc.returncode == 0, errors


@pytest.mark.parametrize("disconnect", [False, True])
async def test_real_chat_process_reads_stdin_and_exits(console, disconnect):
    env = dict(os.environ, MYCLAUDE_HOST=console.config.host, MYCLAUDE_PORT=str(console.config.port))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "myclaude.cli", "chat", env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(15):
            if disconnect:
                await proc.stdout.readuntil(b"> ")
                for writer in list(console.server.active_writers):
                    writer.close()
                # Keep stdin open. Core's EOF alone must terminate the CLI.
                assert await proc.wait() == 1
                assert b"connection to core lost" in await proc.stderr.read()
            else:
                output, errors = await proc.communicate(b"write\ny\nn\ncontinue\n")
                assert proc.returncode == 0, errors
                assert output.count(b"[permission] write_file") == 2
                assert console.messages == ["write", "continue"]
                assert console.decisions == [("first.txt", "allow_once"), ("second.txt", "deny_once")]
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        if proc.stdin:
            proc.stdin.close()
