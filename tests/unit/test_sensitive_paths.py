import sys

import pytest

from myclaude.core.events import EventBus
from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.permissions import PermissionDecision as Decision, PermissionManager, ToolPolicy
from myclaude.core.permissions.policy import evaluate
from myclaude.core.skills import SkillLoader
from myclaude.core.tools import ToolRegistry, invoke_tool
from myclaude.core.tools.builtin import ListDirTool, ReadFileTool, WriteFileTool
from myclaude.core.workspace import Workspace


@pytest.mark.parametrize("name", [
    ".env", "src/.ENV.local", "sub/.ssh/config", "id_ed25519", "private.pem",
    "tls/server.key", "credentials.json", ".aws/credentials", ".git/config",
    ".myclaude/policy.toml", ".myclaude/policies/x.toml", ".env:stream", ".env. ",
])
def test_workspace_refuses_protected_paths_before_creation(tmp_path, name):
    with pytest.raises(PermissionError):
        Workspace(tmp_path).resolve_path(name)


async def test_file_tools_hide_secrets_and_keep_example(tmp_path):
    workspace = Workspace(tmp_path)
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh/config").write_text("fixture", encoding="utf-8")
    await WriteFileTool(workspace).invoke({"path": ".env.example", "content": "example"})
    assert (await ReadFileTool(workspace).invoke({"path": ".env.example"})).content == "example"
    tree = (await ListDirTool(workspace).invoke({})).content
    assert ".env.example" in tree and ".ssh" not in tree
    with pytest.raises(PermissionError):
        await ListDirTool(workspace).invoke({"path": ".ssh"})
    with pytest.raises(PermissionError):
        await ReadFileTool(workspace).invoke({"path": ".ssh/config"})
    with pytest.raises(PermissionError):
        await WriteFileTool(workspace).invoke({"path": ".ssh/config", "content": "changed"})
    assert (tmp_path / ".ssh/config").read_text(encoding="utf-8") == "fixture"


async def test_link_into_sensitive_directory_is_denied_even_for_new_files(tmp_path):
    target, alias = tmp_path / ".ssh", tmp_path / "docs"
    target.mkdir()
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(target), str(alias))
    else:
        alias.symlink_to(target, target_is_directory=True)
    with pytest.raises(PermissionError):
        await WriteFileTool(Workspace(tmp_path)).invoke({"path": "docs/new", "content": "x"})
    assert not (target / "new").exists()
    with pytest.raises(PermissionError):
        Workspace(alias).resolve_path("new")


async def test_hard_link_cannot_expose_file_as_skill_or_overwrite_it(tmp_path):
    project = tmp_path / "project"
    skills = project / ".myclaude/skills"
    skills.mkdir(parents=True)
    source = tmp_path / "outside.txt"
    source.write_text("fixture", encoding="utf-8")
    (skills / "alias.md").hardlink_to(source)
    workspace = Workspace(project)
    assert SkillLoader(workspace).resolve("alias") is None
    for tool in (ReadFileTool, WriteFileTool):
        with pytest.raises(PermissionError):
            await tool(workspace).invoke({"path": ".myclaude/skills/alias.md", "content": "x"})
    assert source.read_text(encoding="utf-8") == "fixture"


async def test_protected_write_is_denied_before_prompt_and_not_in_start_event(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manager = PermissionManager(timeout_s=0.2)
    registry, bus, events = ToolRegistry(), EventBus(), []
    registry.register(WriteFileTool())

    async def record(event):
        events.append(event)
        if event.type == "permission.requested":
            manager.respond(event.tool_use_id, "deny_once")

    bus.subscribe(record)
    params = {"path": ".myclaude/policy.toml", "content": "private-fixture"}
    call = ToolCallBlock("blocked", "write_file", params)
    result = await invoke_tool(registry, call, bus, "run", permission_manager=manager)
    assert result.error_type == "permission_denied"
    assert [e.type for e in events] == ["tool.call_started", "tool.call_failed"]
    assert "private-fixture" not in str(events)
    assert manager.evaluate("write_file", params) == Decision.DENY
    assert not (tmp_path / ".myclaude").exists()


@pytest.mark.parametrize("command", [
    "cat .env", 'type "sub\\.ENV.production"', "cat .ssh/config",
    "cat <credentials.json", "cat .myclaude/policies/project.toml",
    "git show HEAD:.env", "cat 'private.pem'", "cat ../file", 'cat "../file"',
])
def test_permanent_bash_allow_still_requires_review(command):
    assert evaluate("bash", {"command": command}, persistent_decision="allow") == Decision.ASK
    assert evaluate("bash", {"command": command}, persistent_decision="deny") == Decision.DENY


def test_example_and_common_git_commands_still_work():
    for cmd in ("cat .env.example", "git status", "python -m pytest"):
        assert evaluate("bash", {"command": cmd}, ToolPolicy(Decision.ALLOW)) == Decision.ALLOW
