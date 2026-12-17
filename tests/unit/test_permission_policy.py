from __future__ import annotations

import pytest

from myclaude.core.events import EventBus
from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.permissions import (
    PermissionDecision as Decision,
    PermissionManager,
    ToolPolicy,
    load_policy_file,
    save_policy_file,
)
from myclaude.core.permissions.policy import evaluate
from myclaude.core.permissions.storage import project_policy_path
from myclaude.core.workspace import Workspace
from myclaude.core.tools import ToolRegistry, ToolResult, invoke_tool
from myclaude.core.tools.builtin import BashTool


async def check(manager, tool, params, *, session="s1", reply="deny_once"):
    """Record actual approval requests and answer them through the public API."""
    requests = []

    async def respond(event):
        requests.append((event["type"], event["session_id"], event["tool_name"]))
        manager.respond(event["tool_use_id"], reply)

    result = await manager.check_and_wait("t1", tool, params, session, respond)
    assert not manager.pending
    return result, requests


@pytest.mark.parametrize("policy", [
    ToolPolicy(Decision.ALLOW),
    ToolPolicy(Decision.ASK, allow_patterns=[r"^cd\b"]),
])
async def test_outside_command_requires_approval_even_with_allow_rules(policy):
    manager = PermissionManager({"bash": policy})
    params = {"command": "cd .."}
    assert manager.evaluate("bash", params) == Decision.ASK
    result, requests = await check(manager, "bash", params)
    assert requests == [("permission.requested", "s1", "bash")]
    assert result == (False, "deny_once")


async def test_permanent_allow_cannot_skip_outside_approval_after_restart(tmp_path):
    path = tmp_path / "policy.toml"
    manager = PermissionManager(policy_file=path)
    local = {"command": "echo hello"}
    outside = {"command": "cd .."}
    await check(manager, "bash", local, reply="always_allow")
    assert load_policy_file(project_policy_path(path, Workspace())) == {"bash": "allow"}

    for current in (manager, PermissionManager(policy_file=path)):
        assert await check(current, "bash", local) == ((True, "auto_allow"), [])
        for reply in ("allow_once", "deny_once"):
            result, requests = await check(current, "bash", outside, reply=reply)
            assert requests == [("permission.requested", "s1", "bash")]
            assert result == (reply == "allow_once", reply)
        assert current.evaluate("bash", local) == Decision.ALLOW
        assert current.evaluate("bash", outside) == Decision.ASK


@pytest.mark.parametrize("tool, previous, expected", [
    ("read_file", "deny", Decision.DENY),
    ("bash", "deny", Decision.DENY),
    ("external_tool", "allow", Decision.ALLOW),
    ("external_tool", "deny", Decision.DENY),
])
async def test_preview_honors_saved_decisions(tmp_path, tool, previous, expected):
    path = tmp_path / "policy.toml"
    workspace = Workspace()
    save_policy_file({tool: previous}, project_policy_path(path, workspace), workspace=workspace)
    manager = PermissionManager(policy_file=path)
    params = {"command": "cd .."} if tool == "bash" else {}
    assert manager.evaluate(tool, params) == expected
    assert await check(manager, tool, params) == (
        (expected == Decision.ALLOW, f"auto_{previous}"), []
    )


async def test_new_permanent_denial_beats_older_session_allow(tmp_path):
    manager = PermissionManager(policy_file=tmp_path / "policy.toml")
    local = {"command": "echo hello"}
    await check(manager, "bash", local, reply="always_allow")
    result, _ = await check(
        manager, "bash", {"command": "cd .."}, session="s2", reply="always_deny"
    )
    assert result == (False, "always_deny")
    assert manager.evaluate("bash", local, session_id="s1") == Decision.DENY
    assert await check(manager, "bash", local, session="s1") == ((False, "auto_deny"), [])


@pytest.mark.parametrize("policies", [{}, {"bash": ToolPolicy(Decision.ASK)}])
async def test_missing_custom_policy_falls_back_to_ask(policies):
    manager = PermissionManager(policies)
    assert manager.evaluate("read_file", {}) == Decision.ASK
    result, requests = await check(manager, "read_file", {})
    assert result == (False, "deny_once")
    assert requests == [("permission.requested", "s1", "read_file")]


async def test_explicit_deny_wins_over_allows_and_outside_check(tmp_path):
    path = tmp_path / "policy.toml"
    workspace = Workspace()
    save_policy_file({"bash": "allow"}, project_policy_path(path, workspace), workspace=workspace)
    policy = ToolPolicy(Decision.ALLOW, allow_patterns=[".*"], deny_patterns=[r"^cd\b"])
    manager = PermissionManager({"bash": policy}, policy_file=path)
    params = {"command": "cd .."}
    assert evaluate("bash", params, policy) == Decision.DENY
    assert manager.evaluate("bash", params) == Decision.DENY
    assert await check(manager, "bash", params) == ((False, "auto_deny"), [])


async def test_default_denial_stays_denied_for_outside_command():
    manager = PermissionManager({"bash": ToolPolicy(Decision.DENY)})
    params = {"command": "cd .."}
    assert manager.evaluate("bash", params) == Decision.DENY
    assert await check(manager, "bash", params) == ((False, "auto_deny"), [])


async def test_one_time_approval_does_not_change_future_decisions(tmp_path):
    path = tmp_path / "policy.toml"
    manager = PermissionManager(policy_file=path)
    assert manager.evaluate("read_file", {}) == Decision.ALLOW
    assert await check(manager, "read_file", {}) == ((True, "auto_allow"), [])
    for reply in ("allow_once", "deny_once"):
        assert manager.evaluate("write_file", {}) == Decision.ASK
        result, requests = await check(manager, "write_file", {}, reply=reply)
        assert requests == [("permission.requested", "s1", "write_file")]
        assert result == (reply == "allow_once", reply)
    assert not path.exists()


async def test_tool_invocation_only_runs_the_approved_command():
    executed = []
    requested = []

    class RecordingBash(BashTool):
        async def invoke(self, params):
            executed.append(params["command"])
            return ToolResult("ok")

    manager = PermissionManager({"bash": ToolPolicy(Decision.ASK, allow_patterns=["^echo "])})
    registry = ToolRegistry()
    registry.register(RecordingBash())
    bus = EventBus()

    async def decline(event):
        if event.type == "permission.requested":
            requested.append(event.tool_use_id)
            manager.respond(event.tool_use_id, "deny_once")

    bus.subscribe(decline)
    local = ToolCallBlock("local", "bash", {"command": "echo hello"})
    outside = ToolCallBlock("outside", "bash", {"command": r"echo C:\demo"})
    for call, expected, error in [
        (local, Decision.ALLOW, None),
        (outside, Decision.ASK, "permission_denied"),
    ]:
        assert manager.evaluate(call.name, call.input, session_id="s1") == expected
        result = await invoke_tool(
            registry, call, bus, "run", permission_manager=manager, session_id="s1"
        )
        assert result.error_type == error
    assert requested == ["outside"]
    assert executed == ["echo hello"]
