from pathlib import Path

import pytest

from myclaude.core.bus.envelope import HandlerError
from myclaude.core.config import myclaudeconfig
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


async def chat(project, script):
    cfg = myclaudeconfig()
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
        await sm.control(sid, "/cancel-plan")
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
