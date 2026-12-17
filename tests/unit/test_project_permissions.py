import asyncio
import tomllib

import pytest

from myclaude.core.events import EventBus
from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.permissions import PermissionDecision as Decision, PermissionManager
from myclaude.core.tools import ToolRegistry, invoke_tool
from myclaude.core.tools.builtin import WriteFileTool
from myclaude.core.workspace import Workspace


@pytest.fixture
def projects(tmp_path):
    first, second = tmp_path / "one/demo", tmp_path / "two/demo"
    for path in (first, second):
        path.mkdir(parents=True)
    return tmp_path / "policy.toml", Workspace(first), Workspace(second)


async def approve(manager, workspace, reply, *, session="s", tool="bash", uid="call"):
    async def respond(event):
        manager.respond(event["tool_use_id"], reply)

    return await manager.check_and_wait(
        uid, tool, {"command": "echo demo"}, session, respond, workspace=workspace
    )


async def test_same_name_and_parent_projects_are_independent_even_after_restart(projects):
    path, a, b = projects
    manager = PermissionManager(policy_file=path)
    assert await approve(manager, a, "always_allow") == (True, "always_allow")
    assert manager.evaluate("bash", {}, "s", workspace=b) == Decision.ASK
    assert await approve(manager, b, "always_deny") == (False, "always_deny")
    for current in (manager, PermissionManager(policy_file=path)):
        assert await approve(current, a, "deny_once", session="other") == (True, "auto_allow")
        assert await approve(current, b, "allow_once") == (False, "auto_deny")
        assert current.evaluate("bash", {}, workspace=Workspace(a.root.parent)) == Decision.ASK
        assert current.evaluate("bash", {"command": "cat .env"}, workspace=a) == Decision.ASK
    assert not path.exists()
    assert len(list((path.parent / "policies").glob("*.toml"))) == 2


async def test_legacy_only_inherits_denies_and_never_rewrites_original(projects):
    path, a, b = projects
    original = '[always]\nbash = "allow"\nwrite_file = "deny"\n[other]\nread_file = "deny"\n'
    path.write_text(original, encoding="utf-8")
    manager = PermissionManager(policy_file=path)
    for project in (a, b):
        assert manager.evaluate("bash", {}, workspace=project) == Decision.ASK
        assert manager.evaluate("write_file", {}, workspace=project) == Decision.DENY
        assert manager.evaluate("read_file", {}, workspace=project) == Decision.ALLOW
    await approve(manager, a, "always_allow")
    assert path.read_text(encoding="utf-8") == original
    assert PermissionManager(policy_file=path).evaluate("bash", {}, workspace=b) == Decision.ASK


def test_legacy_unquoted_dotted_tools_keep_their_original_names(projects):
    path, a, _ = projects
    path.write_text('[always]\nserver__files.read = "deny"\nserver__files.edit = "allow"\n',
                    encoding="utf-8")
    manager = PermissionManager(policy_file=path)
    assert manager.evaluate("server__files.read", {}, workspace=a) == Decision.DENY
    assert manager.evaluate("server__files.edit", {}, workspace=a) == Decision.ASK


async def test_policy_copied_to_another_projects_filename_never_grants_access(projects):
    path, a, b = projects
    manager = PermissionManager(policy_file=path)
    await approve(manager, a, "always_allow")
    first, = (path.parent / "policies").glob("*.toml")
    await approve(manager, b, "always_deny")
    other, = (p for p in first.parent.glob("*.toml") if p != first)
    other.write_bytes(first.read_bytes())
    restarted = PermissionManager(policy_file=path)
    assert restarted.evaluate("bash", {}, workspace=b) == Decision.DENY


async def test_failed_save_does_not_cache_an_allow(projects):
    path, a, _ = projects
    manager = PermissionManager(policy_file=path)
    assert manager.evaluate("bash", {}, workspace=a) == Decision.ASK
    (path.parent / "policies").write_text("not a directory", encoding="utf-8")
    assert await approve(manager, a, "always_allow") == (True, "allow_once")
    assert manager.evaluate("bash", {}, workspace=a) == Decision.ASK
    assert not path.exists()


async def test_one_time_decisions_and_forged_repository_policy(projects):
    path, a, b = projects
    settings = a.root / ".myclaude"
    settings.mkdir()
    (settings / "policy.toml").write_text('[always]\nbash = "allow"\n', encoding="utf-8")
    manager = PermissionManager(policy_file=path)
    assert await approve(manager, a, "deny_once") == (False, "deny_once")
    assert await approve(manager, b, "allow_once") == (True, "allow_once")
    assert not path.exists() and not (path.parent / "policies").exists()


async def test_invocation_uses_registry_workspace_for_reading_and_saving_decisions(projects):
    path, a, b = projects
    manager = PermissionManager(policy_file=path)
    bus, requests = EventBus(), []

    async def respond(event):
        if event.type == "permission.requested":
            requests.append(event.session_id)
            manager.respond(event.tool_use_id, "always_allow" if event.session_id == "A" else "deny_once")

    bus.subscribe(respond)
    for session, workspace in [("A", a), ("B", b), ("A2", a)]:
        registry = ToolRegistry()
        registry.register(WriteFileTool(workspace))
        call = ToolCallBlock(session, "write_file", {"path": "out", "content": session})
        result = await invoke_tool(registry, call, bus, session, permission_manager=manager, session_id=session)
        assert result.is_error == (session == "B")
    assert requests == ["A", "B"]
    assert (a.root / "out").read_text(encoding="utf-8") == "A2"
    assert not (b.root / "out").exists()


async def test_pending_denial_cannot_be_overwritten_by_stale_allow(projects):
    path, a, _ = projects
    manager = PermissionManager(policy_file=path)
    waiting = asyncio.Event()

    async def pause(event):
        waiting.set()

    task = asyncio.create_task(manager.check_and_wait("first", "bash", {}, "s1", pause, workspace=a))
    await asyncio.wait_for(waiting.wait(), timeout=2)
    assert await approve(manager, a, "always_deny", session="s2") == (False, "always_deny")
    manager.respond("first", "always_allow")
    assert (await task)[0] is False
    assert PermissionManager(policy_file=path).evaluate("bash", {}, workspace=a) == Decision.DENY


async def test_concurrent_duplicate_id_does_not_steal_pending_request(projects):
    path, a, b = projects
    manager = PermissionManager(policy_file=path, timeout_s=1)
    waiting = asyncio.Event()

    async def pause(event):
        waiting.set()

    task = asyncio.create_task(manager.check_and_wait("call", "bash", {}, "s1", pause, workspace=a))
    await asyncio.wait_for(waiting.wait(), timeout=2)
    assert await approve(manager, b, "always_allow") == (False, "auto_deny")
    manager.respond("call", "allow_once")
    assert await task == (True, "allow_once")
    assert manager.evaluate("bash", {}, workspace=b) == Decision.ASK


async def test_tool_names_are_quoted_and_bad_policy_fails_closed(projects):
    path, a, b = projects
    manager = PermissionManager(policy_file=path)
    tool = 'plugin__name.with"quote'
    await approve(manager, a, "always_allow", tool=tool)
    files = list((path.parent / "policies").glob("*.toml"))
    assert len(files) == 1
    assert tomllib.loads(files[0].read_text(encoding="utf-8"))["always"] == {tool: "allow"}
    assert PermissionManager(policy_file=path).evaluate(tool, {}, workspace=a) == Decision.ALLOW
    files[0].write_text("[broken", encoding="utf-8")
    restarted = PermissionManager(policy_file=path)
    assert restarted.evaluate("read_file", {}, workspace=a) == Decision.DENY
    assert restarted.evaluate("read_file", {}, workspace=b) == Decision.ALLOW
