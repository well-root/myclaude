from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from myclaude.core.agents import AgentProfileLoader
from myclaude.core.config import myclaudeconfig
from myclaude.core.context import ExecutionContext
from myclaude.core.events import EventBus
from myclaude.core.llm.types import LLMResponse, ToolCallBlock
from myclaude.core.runner import AgentRunner
from myclaude.core.session import Session, SessionManager, SessionStore
from myclaude.core.skills import SkillLoader
from myclaude.core.subagent import AgentResultTool, BackgroundTaskRegistry
from myclaude.core.workspace import Workspace, WorkspaceRoots


@pytest.fixture
def projects(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for key in ("MYCLAUDE_CONFIG", "MYCLAUDE_MAX_STEPS", "MYCLAUDE_WORKSPACE_ROOTS",
                "MYCLAUDE_LLM_DEFAULT_MODEL", "MYCLAUDE_COMPACT_TOOL_LIMIT", "MYCLAUDE_COMPACT_TOOL_KEEP"):
        monkeypatch.delenv(key, raising=False)
    roots = [tmp_path / name for name in ("daemon", "alpha", "beta")]
    for index, root in enumerate(roots):
        settings = root / ".myclaude"
        (settings / "skills").mkdir(parents=True)
        (settings / "agents").mkdir()
        (root / "name.txt").write_text(root.name, encoding="utf-8")
        (settings / "context.md").write_text(f"project-{root.name}", encoding="utf-8")
        (settings / "config.toml").write_text(
            f'[agent]\nmax_steps = {index + 3}\n[llm]\ndefault_model = "{root.name}"\n',
            encoding="utf-8",
        )
        (settings / "skills" / "inspect.md").write_text(
            f"---\nallowed_tools: [read_file]\n---\ninspect-{root.name} $ARGUMENTS", encoding="utf-8"
        )
        (settings / "agents" / "inspector.toml").write_text(
            f'[agent]\nsystem_prompt = "role-{root.name}"\nallowed_tools = ["read_file"]\n',
            encoding="utf-8",
        )
    monkeypatch.chdir(roots[0])
    return roots


def test_root_selection_is_fixed_at_startup(projects, monkeypatch):
    daemon, alpha, beta = projects
    roots = WorkspaceRoots()
    assert roots.select(None).root == daemon
    assert roots.select(str(daemon / ".myclaude")).root == daemon / ".myclaude"
    monkeypatch.setenv("MYCLAUDE_WORKSPACE_ROOTS", os.pathsep.join(map(str, [alpha, beta])))
    with pytest.raises(PermissionError):
        roots.select(str(alpha))
    expanded = WorkspaceRoots()
    assert expanded.select(str(alpha)).root == alpha
    assert expanded.select(str(beta)).root == beta
    for path in ("", ".", "../alpha", str(daemon / "missing"), str(daemon / "name.txt")):
        with pytest.raises((ValueError, OSError)):
            expanded.select(path)


async def test_session_metadata_settings_and_legacy_fallback(projects, tmp_path):
    daemon, alpha, _ = projects
    store = SessionStore(tmp_path / "sessions")
    manager = SessionManager(store, lambda: AgentRunner(myclaudeconfig()), EventBus())
    session = await manager.create("chat", workspace=Workspace(alpha))
    assert session.config.agent.max_steps == 4
    assert session.config.llm.default_model == "alpha"
    assert store.read_meta(session.id).workspace.root == alpha
    legacy = session.to_dict()
    assert legacy.pop("workspace_root") == str(alpha)
    assert "config" not in legacy
    assert Session.from_dict(legacy).workspace.root == daemon


async def test_concurrent_sessions_read_own_files_context_and_skill(projects, tmp_path):
    daemon, alpha, beta = projects
    store = SessionStore(tmp_path / "sessions")
    barrier = asyncio.Barrier(2)

    class Provider:
        async def chat(self, *, step, tool_schemas, system, messages, **kwargs):
            if step == 1:
                await asyncio.wait_for(barrier.wait(), timeout=5)
                assert [t["name"] for t in tool_schemas] == ["read_file"]
                return LLMResponse("tool_use", tool_calls=[
                    ToolCallBlock("read", "read_file", {"path": "name.txt"})
                ])
            name = messages[-1]["content"][0]["content"]
            assert f"project-{name}" in system
            assert f"inspect-{name} example" in system
            assert "project-daemon" not in system
            return LLMResponse("end_turn", text=name)

    manager = SessionManager(
        store, lambda: AgentRunner(myclaudeconfig(), provider=Provider()), EventBus()
    )
    sessions = [await manager.create("chat", workspace=Workspace(p)) for p in (alpha, beta)]
    await asyncio.gather(*(manager.seed_message(s.id, "/inspect example") for s in sessions))
    for session, project in zip(sessions, (alpha, beta)):
        last = (await manager.get_history(session.id))[-1]
        assert last == {"role": "assistant", "content": [{"type": "text", "text": project.name}]}
    assert Path.cwd() == daemon


async def test_child_inherits_project_and_role(projects, tmp_path):
    _, alpha, _ = projects
    workspace = Workspace(alpha)
    assert "inspect" in SkillLoader(workspace).list_all()
    assert AgentProfileLoader(workspace).load("inspector").system_prompt == "role-alpha"
    observed = []

    class Provider:
        async def chat(self, *, step, run_id, messages, system, tool_schemas, **kwargs):
            if run_id == "parent" and step == 1:
                return LLMResponse("tool_use", tool_calls=[ToolCallBlock("spawn", "spawn_agent", {
                    "prompt": "inspect", "description": "read", "subagent_type": "inspector",
                })])
            if run_id != "parent" and step == 1:
                observed.append(("role-alpha" in system, [t["name"] for t in tool_schemas]))
                return LLMResponse("tool_use", tool_calls=[
                    ToolCallBlock("read", "read_file", {"path": "name.txt"})
                ])
            return LLMResponse("end_turn", text=messages[-1]["content"][0]["content"])

    store = SessionStore(tmp_path / "sessions")
    manager = SessionManager(
        store, lambda: AgentRunner(myclaudeconfig(), provider=Provider()), EventBus()
    )
    session = await manager.create("chat", workspace=workspace)
    await manager.seed_message(session.id, "go", run_id="parent")
    assert observed == [(True, ["read_file"])]
    assert (await manager.get_history(session.id))[-1]["content"][0]["text"] == "alpha"


async def test_background_results_cannot_cross_sessions():
    registry = BackgroundTaskRegistry()
    context = ExecutionContext(run_id="child", goal="inspect", max_steps=1, result="alpha")
    task = asyncio.create_task(asyncio.sleep(0))
    registry.register("child", task, context, session_id="a")
    await task
    own = await AgentResultTool(registry, session_id="a").invoke({"run_id": "child"})
    other = await AgentResultTool(registry, session_id="b").invoke({"run_id": "child"})
    assert own.content == "alpha"
    assert other.is_error and "alpha" not in other.content


async def test_session_compaction_budgets_do_not_affect_other_projects(projects, tmp_path):
    _, alpha, beta = projects
    (alpha / ".myclaude/config.toml").write_text(
        "[compaction]\ntool_result_limit = 8\ntool_result_keep = 4\n", encoding="utf-8"
    )
    store = SessionStore(tmp_path / "sessions")
    manager = SessionManager(store, lambda: AgentRunner(myclaudeconfig()), EventBus())
    sessions = [await manager.create("chat", workspace=Workspace(p)) for p in (alpha, beta)]
    for session in sessions:
        store.append_message(session.id, "assistant", [{"type": "tool_use", "id": "t"}])
        store.append_message(session.id, "user", [
            {"type": "tool_result", "tool_use_id": "t", "content": "abcdefghijk"}
        ])
    a, b = [await manager.get_history(s.id) for s in sessions]
    assert a[-1]["content"][0]["content"].startswith("abcd\n[...")
    assert b[-1]["content"][0]["content"] == "abcdefghijk"


async def test_unreadable_project_context_finishes_run_without_calling_model(projects, tmp_path):
    _, alpha, _ = projects
    (alpha / ".myclaude/context.md").write_bytes(b"\xff")
    bus = EventBus()
    events = []

    async def record(event):
        events.append(event.type)

    class NoModel:
        async def chat(self, **kwargs):
            pytest.fail("invalid context must stop the run before calling the model")

    bus.subscribe(record)
    store = SessionStore(tmp_path / "sessions")
    runner = AgentRunner(myclaudeconfig(), bus=bus, provider=NoModel())
    manager = SessionManager(store, lambda: runner, bus)
    session = await manager.create("one_shot", workspace=Workspace(alpha))
    outcome = await runner.run_and_capture("demo", session=session, store=store)
    assert outcome.status == "failed" and outcome.reason == "context_error"
    assert events == ["session.created", "run.started", "run.finished"]
