import asyncio
import os
import sys
from pathlib import Path

import pytest

from myclaude.core.config import _apply_toml, myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.types import LLMResponse, ToolCallBlock, UsageStats
from myclaude.core.runner import AgentRunner
from myclaude.core.session import SessionManager, SessionStore
from myclaude.core.tools.builtin import BashTool
from myclaude.core.workspace import Workspace


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    return tmp_path


async def test_children_share_parent_tokens_and_budget(project):
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"budget":{"max_tokens_per_run":10,"input_per_million":2,
                                "output_per_million":5}, "limits":{"model_calls":1}})
    calls = []

    class Provider:
        async def chat(self, *, run_id, step, **kw):
            calls.append(run_id)
            usage = UsageStats(2,1,1,1)
            if run_id == "parent" and step == 1:
                return LLMResponse("tool_use", [ToolCallBlock("spawn","spawn_agent",
                    {"description":"help","prompt":"hello"})], usage=usage)
            return LLMResponse("end_turn", text="ok", usage=usage)

    bus = EventBus()
    results = []

    async def observe(e):
        if e.type == "run.finished":
            results.append(e.reason)

    bus.subscribe(observe)
    manager = SessionManager(SessionStore(project/"sessions"),
        lambda:AgentRunner(cfg, bus=bus, provider=Provider()), bus)
    s = await manager.create("chat")
    await asyncio.wait_for(manager.seed_message(s.id,"go",run_id="parent"), 3)
    assert len(calls) == 2 and calls[1] != "parent"
    assert results == ["budget_exceeded"]
    assert s.usage.tokens == 10 and s.usage.cost == pytest.approx(0.000026)
    await manager.seed_message(s.id,"second",run_id="second")
    assert results[-1] is None and s.usage.tokens == 15


async def test_simultaneous_sessions_queue_model_calls(project):
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"limits":{"model_calls":1}})
    from myclaude.core.resources import Scheduler
    scheduler = Scheduler(cfg.limits)
    active = peak = 0

    class Provider:
        async def chat(self, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(.05)
            active -= 1
            return LLMResponse("end_turn", text="done")

    mgr = SessionManager(SessionStore(project/"sessions"), lambda:AgentRunner(
        cfg,provider=Provider(),scheduler=scheduler), EventBus())
    chats = [await mgr.create("chat") for _ in range(4)]
    await asyncio.gather(*(mgr.seed_message(s.id,"go") for s in chats))
    assert peak == 1 and all(len(awaitable.run_ids) == 1 for awaitable in chats)


async def test_session_budget_stops_next_request(project):
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"budget":{"max_cost_per_session":0.00001,"input_per_million":1,
                                "output_per_million":2}})
    calls = []

    class Provider:
        async def chat(self, **kwargs):
            calls.append(1)
            return LLMResponse("end_turn",text="ok", usage=UsageStats(8,1))

    sm = SessionManager(SessionStore(project/"sessions"),lambda:AgentRunner(cfg,provider=Provider()),EventBus())
    s = await sm.create("chat")
    await sm.seed_message(s.id,"one")
    await sm.seed_message(s.id,"two")
    assert len(calls) == 1


async def test_manual_compact_persists_billing_without_replacing_chat_turn(project):
    class Provider:
        async def chat(self, *, run_id, **kwargs):
            usage = UsageStats(9, 1) if run_id == "compact" else UsageStats(2, 1)
            return LLMResponse("end_turn", text="brief", usage=usage)

    store = SessionStore(project / "sessions")
    runner = AgentRunner(myclaudeconfig(), provider=Provider())
    manager = SessionManager(store, lambda: runner, EventBus(),
                             provider_factory=lambda s: runner.manage_provider(Provider(), s))
    chat = await manager.create("chat")
    await manager.seed_message(chat.id, "long conversation")
    await manager.compact(chat.id)
    assert manager.usage(chat.id)["turn"]["tokens"] == 3
    assert store.read_meta(chat.id).usage.tokens == 13


async def test_shell_no_secret_inheritance(project,monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake_marker_for_local_test")
    cmd = "set ANTHROPIC_API_KEY" if os.name == "nt" else "printenv ANTHROPIC_API_KEY"
    result = await BashTool().invoke({"command":cmd})
    assert "fake_marker_for_local_test" not in result.content


async def test_docker_fails_closed_when_unavailable(project,monkeypatch):
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"shell":{"mode":"docker","image":"alpine:3.21"}})
    monkeypatch.setenv("PATH","")
    tool = BashTool(Workspace(), shell=cfg.shell)
    result = await tool.invoke({"command":"echo unsafe > local.txt"})
    assert result.is_error and not (project/"local.txt").exists()


def test_snapshot_excludes_sensitive_hidden_and_hardlinks(project):
    from myclaude.core.shell import copy_snapshot, docker_args
    cfg = myclaudeconfig()
    repo = project / "project"
    repo.mkdir()
    (repo / "source.py").write_text("print(1)")
    (repo / ".ssh").mkdir()
    (repo / ".ssh/file").write_text("private")
    (repo / "private.key").write_text("fake")
    (repo / "alias.txt").hardlink_to(repo / "private.key")
    out = project / "copy"
    out.mkdir()
    copy_snapshot(Workspace(repo), out)
    assert [x.name for x in out.iterdir()] == ["source.py"]
    args = docker_args("docker", cfg.shell, out, "demo", "echo ok")
    for flag in ["--network=none", "--read-only", "--cap-drop=ALL", "--pull=never"]:
        assert flag in args
    assert "readonly" in str(args) and str(repo) not in str(args)


@pytest.mark.parametrize("data", [
    {"budget":{"max_tokens_per_session":-1}},{"limits":{"shells":0}},
    {"shell":{"mode":"oops"}},{"budget":{"max_cost_per_session":2}},
])
def test_invalid_limits_fail_early(data):
    with pytest.raises(SystemExit):
        _apply_toml(myclaudeconfig(),data)


async def test_background_limits_reject_until_finished(project):
    from myclaude.core.resources import Scheduler
    from myclaude.core.subagent import SpawnAgentTool, BackgroundTaskRegistry
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"limits":{"background":2,"background_per_session":1}})
    gate = asyncio.Event()

    class Provider:
        async def chat(self, **kwargs):
            await gate.wait()
            return LLMResponse("end_turn", text="ok")

    registry = BackgroundTaskRegistry()
    scheduler = Scheduler(cfg.limits)

    async def start(sid):
        tool = SpawnAgentTool(Provider(), EventBus(), "parent", None, 2, registry,
                              project / "runs", sid, scheduler=scheduler)
        return await tool.invoke({"description":"demo", "prompt":"hello", "run_in_background":True})

    try:
        assert not (await start("a")).is_error
        assert (await start("a")).error_type == "busy"
        assert not (await start("b")).is_error
        assert (await start("c")).error_type == "busy"
        gate.set()
        await asyncio.gather(*(t for t, _ in registry.all()))
        assert not (await start("c")).is_error
    finally:
        await registry.cancel_all()


async def test_docker_driver_sees_snapshot_only_and_cleans_up(project, monkeypatch):
    from myclaude.core import shell
    import json
    repo = project / "repo"
    repo.mkdir()
    (repo / "safe.py").write_text("print('hello')")
    (repo / "private.key").write_text("fixture")
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"shell":{"mode":"docker"}})
    original = shell.docker_args

    def fixture_args(exe, config, directory, name, command):
        args = original(exe, config, directory, name, command)
        check = ("import json,os,sys;print(json.dumps([os.getcwd(),os.listdir(),sys.argv[1:]]))")
        return [sys.executable, "-B", "-c", check, *args[1:]]

    monkeypatch.setattr(shell.shutil, "which", lambda command: sys.executable)
    monkeypatch.setattr(shell, "docker_args", fixture_args)
    result = await BashTool(Workspace(repo),shell=cfg.shell).invoke({"command":"echo demo"})
    assert not result.is_error
    temp, files, argv = json.loads(result.content)
    assert files == ["safe.py"] and not Path(temp).exists()
    assert "--network=none" in argv and "--read-only" in argv and "--memory=512m" in argv


async def test_shell_limit_is_shared_and_released_on_cancel(project,monkeypatch):
    from myclaude.core.resources import Scheduler
    from myclaude.core.tools.builtin import bash
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"limits":{"shells":1}})
    scheduler = Scheduler(cfg.limits)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def execute(workspace, shell, command, timeout):
        calls.append(command)
        entered.set()
        await release.wait()
        return 0,"complete"

    monkeypatch.setattr(bash, "execute_shell", execute)
    first = asyncio.create_task(BashTool(scheduler=scheduler).invoke({"command":"first"}))
    await asyncio.wait_for(entered.wait(), 2)
    next_task = asyncio.create_task(BashTool(scheduler=scheduler).invoke({"command":"second"}))
    await asyncio.sleep(0)
    assert calls == ["first"]
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert (await asyncio.wait_for(next_task, 2)).content == "complete"
