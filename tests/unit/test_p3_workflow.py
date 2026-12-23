from pathlib import Path

import pytest

from myclaude.core.bus.envelope import HandlerError
from myclaude.core.config import myclaudeconfig, _apply_toml
from myclaude.core.events import EventBus
from myclaude.core.llm.types import LLMResponse, ToolCallBlock
from myclaude.core.runner import AgentRunner
from myclaude.core.session import SessionManager, SessionStore
from myclaude.core.workspace import Workspace


@pytest.fixture
def project(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("MYCLAUDE_CONFIG", "MYCLAUDE_MAX_STEPS"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


def write(name, text):
    return ToolCallBlock(name, "write_file", dict(path=name, content=text))


class Script:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.requests = []

    async def chat(self, **kw):
        self.requests.append((kw["system"], {s["name"] for s in kw["tool_schemas"]}, list(kw["messages"])))
        reply = next(self.replies)
        if isinstance(reply, str):
            return LLMResponse("end_turn", text=reply)
        return LLMResponse("tool_use", reply)


async def chat(project, script, **options):
    cfg = myclaudeconfig()
    if options:
        _apply_toml(cfg, {"workflow": options})
    bus = EventBus()
    events = []

    async def record(e):
        if e.type == "run.finished":
            events.append((e.status, e.reason))

    bus.subscribe(record)
    sm = SessionManager(SessionStore(project.parent/"history"),
                        lambda: AgentRunner(cfg, provider=script, bus=bus), bus)
    session = await sm.create("chat")
    return sm, session.id, events


async def test_plan_blocks_writes_until_explicit_approval(project):
    script = Script([write("a", "no")], "first plan", "updated plan", [write("a", "yes")], "done")
    sm, sid, events = await chat(project, script)
    await sm.seed_message(sid, "/plan create a")
    await sm.seed_message(sid, "refine")
    assert not Path("a").exists()
    for _, tools, _ in script.requests:
        assert not tools & {"write_file", "edit_file", "bash", "spawn_agent", "git_commit"}
    await sm.seed_message(sid, "/approve")
    assert Path("a").read_text() == "yes"
    assert "updated plan" in script.requests[-1][0]
    with pytest.raises(HandlerError):
        await sm.seed_message(sid, "/approve")


async def test_cancel_plan_requires_new_plan_and_controls_reject_closed(project):
    sm, sid, _ = await chat(project, Script("steps"))
    await sm.seed_message(sid, "/plan test")
    await sm.control(sid, "/cancel-plan")
    with pytest.raises(HandlerError):
        await sm.seed_message(sid, "/approve")
    await sm.close(sid)
    with pytest.raises(HandlerError):
        await sm.control(sid, "/checkpoint")


async def test_undo_preserves_preexisting_bytes_and_stops_on_user_changes(project):
    Path("a").write_bytes(b"my draft\r\n")
    sm, sid, _ = await chat(project, Script([write("a", "one")], "ok", [write("a", "two")], "ok"))
    await sm.seed_message(sid, "edit")
    assert "-my draft" in await sm.control(sid, "/diff")
    await sm.seed_message(sid, "edit")
    await sm.control(sid, "/undo")
    assert Path("a").read_bytes() == b"one"
    Path("a").write_text("user edit")
    with pytest.raises(HandlerError):
        await sm.control(sid, "/undo")
    assert Path("a").read_text() == "user edit"
    Path("a").write_bytes(b"one")
    await sm.control(sid, "/undo")
    assert Path("a").read_bytes() == b"my draft\r\n"


async def test_restore_validates_entire_batch_and_requires_explicit_delete(project):
    Path("a").write_text("old")
    sm, sid, _ = await chat(project, Script([write("a", "one")], "ok", [write("b", "two")], "ok"))
    await sm.control(sid, "/checkpoint")
    await sm.seed_message(sid, "edit")
    await sm.seed_message(sid, "more")
    assert "b" in await sm.control(sid, "/checkpoints")
    assert "--delete-new" in await sm.control(sid, "/restore 1")
    assert Path("b").exists()
    Path("b").write_text("changed")
    with pytest.raises(HandlerError):
        await sm.control(sid, "/restore 1 --delete-new")
    assert Path("a").read_text() == "one"
    Path("b").write_text("two")
    await sm.control(sid, "/restore 1 --delete-new")
    assert Path("a").read_text() == "old" and not Path("b").exists()


@pytest.mark.parametrize("fix", [True, False])
async def test_automatic_verification_bounds_repairs_and_reports_failures(project, fix):
    cmd = 'python -c "from pathlib import Path; import sys; sys.exit(Path(\'a\').read_text()!=\'ok\')"'
    script = Script([write("a", "bad")], "done", [write("a", "ok" if fix else "bad")], "again", "again")
    sm, sid, events = await chat(project, script, test_command=cmd)
    await sm.seed_message(sid, "edit")
    assert len(script.requests) == (4 if fix else 5)
    assert "exit 1" in str(script.requests[2][2][-1])
    assert events[-1] == (("success", None) if fix else ("failed", "verification_failed"))


def test_project_config_cannot_enable_automatic_commands(project):
    from myclaude.core.config import get_workspace_config
    Path(".myclaude").mkdir()
    Path(".myclaude/config.toml").write_text('[workflow]\ntest_command="echo unsafe"')
    assert not get_workspace_config(Workspace()).workflow.test_command


async def test_control_commands_never_become_model_messages(project):
    script = Script("unexpected")
    sm, sid, _ = await chat(project, script)
    with pytest.raises(HandlerError):
        await sm.seed_message(sid, "/remember local only")
    assert not script.requests and not await sm.get_history(sid)


async def test_checkpoint_released_on_close(project):
    s = Script([write("a","changed")], "ok")
    sm, sid, _ = await chat(project, s)
    await sm.seed_message(sid, "edit")
    await sm.close(sid)
    assert not sm._get_session(sid).journal.points


async def test_real_clients_isolate_controls_and_support_workflow_rpc(project, running_daemon):
    import asyncio
    from myclaude.core.transport.socket_client import SocketClient, IpcError
    first, other = [SocketClient(*running_daemon) for _ in range(2)]
    readers = []
    try:
        for client in (first, other):
            await client.connect()
            readers.append(asyncio.create_task(client.run_event_loop()))
        sid = (await first.send_command("session.create", {}))["session_id"]
        args = {"session_id":sid,"content":"/checkpoint"}
        with pytest.raises(IpcError):
            await other.send_command("session.control", args)
        assert "1" in (await first.send_command("session.control", args))["text"]
        with pytest.raises(IpcError, match="No plan"):
            await first.send_command("session.workflow", {**args,"content":"/approve"})
        await first.send_command("session.close", {"session_id": sid})
        with pytest.raises(IpcError):
            await first.send_command("session.control", args)
    finally:
        for client in (first, other):
            await client.close()
        await asyncio.gather(*readers)


async def test_cli_never_falls_back_to_normal_chat_on_old_core(project, monkeypatch):
    from myclaude.cli.commands import chat as cli
    from .test_cli_chat import supply
    from myclaude.core.transport.socket_client import IpcError

    class Old:
        messages = []

        async def send_workspace_command(self, method, params):
            return {"session_id":"old"}

        async def send_command(self, method, params):
            if method == "session.workflow":
                raise IpcError(-32601, "method not found")
            if method == "session.send_message":
                self.messages.append(params["content"])
            return {}
    old = Old()
    supply(monkeypatch, "/plan something")
    await cli._chat_session(old, cli.ChatPrinter())
    assert old.messages == []


async def test_checkpoint_handles_many_small_files_in_one_turn(project):
    for i in range(20):
        Path(str(i)).write_text("old")
    script = Script([write(str(i), "new") for i in range(20)], "ok")
    sm, sid, _ = await chat(project, script)
    await sm.seed_message(sid, "edit")
    assert all(Path(str(i)).read_text() == "new" for i in range(20))
    await sm.control(sid, "/undo")
    assert all(Path(str(i)).read_text() == "old" for i in range(20))


async def test_diff_computation_does_not_block_core(project, monkeypatch):
    import threading
    from myclaude.core.tools.builtin import write_file
    script = Script([write("a", "changed")], "ok")
    sm, sid, _ = await chat(project, script)
    await sm.seed_message(sid, "edit")
    main = threading.get_ident()
    diff = write_file._diff

    def checked(*args):
        assert threading.get_ident() != main
        return diff(*args)

    monkeypatch.setattr(write_file, "_diff", checked)
    assert "+changed" in await sm.control(sid, "/diff")
