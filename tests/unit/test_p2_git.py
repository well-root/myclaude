import os
import subprocess

import pytest

from myclaude.core.config import myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.permissions import PermissionManager
from myclaude.core.runner import AgentRunner
from myclaude.core.task.manager import TaskManager
from myclaude.core.tools.invocation import invoke_tool
from myclaude.core.workspace import Workspace


@pytest.fixture
def project(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    for key in ("USERPROFILE","HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root).decode("utf8").strip()

    git("init", "-q")
    git("config", "user.name", "Local Test")
    git("config", "user.email", "example@example.invalid")
    git("config", "core.autocrlf", "false")
    for name in ("a.txt", "b.txt", "secret.key", "other.txt"):
        (root / name).write_bytes(b"start\n")
    git("add", "--", "a.txt", "b.txt", "secret.key", "other.txt")
    git("commit", "-qm", "initial")
    (root / "a.txt").write_bytes(b"partial\n")
    (root / "b.txt").write_bytes(b"unrelated\n")
    git("add", "--", "a.txt", "b.txt")
    (root / "a.txt").write_bytes(b"final\n")
    (root / "secret.key").write_bytes(b"private_marker\n")
    (root / "new.txt").write_bytes(b"new\n")
    tools = AgentRunner(myclaudeconfig())._build_registry(
        TaskManager(tmp_path / "tasks"), workspace=Workspace(root), max_steps=3,
    )
    return root, git, tools


async def run(project, name, params, approve=lambda event: "allow_once", manager=None):
    root, git, tools = project
    bus = EventBus()
    manager = manager or PermissionManager(timeout_s=1)

    async def respond(event):
        if event.type == "permission.requested":
            manager.respond(event.tool_use_id, approve(event))

    bus.subscribe(respond)
    return await invoke_tool(tools, ToolCallBlock("call", name, params), bus,
                             "run", permission_manager=manager, session_id="owner")


async def test_status_diff_and_staged_diff_respect_file_boundaries(project):
    status = await run(project, "git_status", {})
    assert "a.txt" in status.content and "new.txt" in status.content
    assert "secret.key" not in status.content
    diff = await run(project, "git_diff", {})
    assert "+final" in diff.content and "+unrelated" in diff.content
    assert "private_marker" not in diff.content
    staged = await run(project, "git_diff", {"paths":["a.txt"],"staged":True})
    assert "+partial" in staged.content and "b.txt" not in staged.content


async def test_staged_diff_cannot_expand_missing_path_to_protected_descendants(project):
    root, git, tools = project
    oid = git("hash-object", "-w", "secret.key")
    git("update-index", "--add", "--cacheinfo", f"100644,{oid},absent/private.key")
    result = await run(project, "git_diff", {"paths":["absent"], "staged":True})
    assert "private_marker" not in result.content and "private.key" not in result.content


async def test_commit_only_named_whole_file_and_review_every_time(project):
    root, git, tools = project
    manager = PermissionManager(timeout_s=2)
    prompts = []

    def approve(event):
        prompts.append(event.param_preview)
        return "always_allow" if len(prompts) == 1 else "deny_once"

    manager.update_policy(Workspace(root), "git_commit", "allow")
    params = {"paths":["a.txt"], "message":"approve exact change"}
    first = await run(project, "git_commit", params, approve, manager)
    assert not first.is_error, first.content
    assert len(prompts) == 1 and "+final" in prompts[0] and "approve exact change" in prompts[0]
    assert "b.txt" not in prompts[0]
    assert git("show","HEAD:a.txt") == "final"
    assert git("show","HEAD:b.txt") == "start"
    assert git("diff","--cached","--name-only") == "b.txt"
    assert git("show",":b.txt") == "unrelated"
    (root/"a.txt").write_bytes(b"next\n")
    second = await run(project, "git_commit", params, approve, manager)
    assert len(prompts) == 2 and second.error_type == "permission_denied"
    assert git("rev-list","--count","HEAD") == "2"


async def test_commit_invalidates_approval_after_external_edit(project):
    root, git, tools = project

    def approve(event):
        (root / "a.txt").write_bytes(b"newer\n")
        return "allow_once"

    res = await run(project, "git_commit", {"paths":["a.txt"],"message":"reviewed"}, approve)
    assert res.error_type == "conflict"
    assert git("rev-list","--count","HEAD") == "1"
    assert git("show",":a.txt") == "partial"


@pytest.mark.parametrize("path", ["secret.key", "new.txt", ".", "../a.txt", "*.txt", ".git/config"])
async def test_reject_nonliteral_untracked_or_protected_paths_before_approval(project, path):
    seen = []
    result = await run(project, "git_commit", {"paths":["a.txt",path], "message":"test"},
                       lambda e: seen.append(e) or "allow_once")
    assert result.is_error and result.error_type != "runtime_error"
    assert not seen and project[1]("rev-list","--count","HEAD") == "1"


async def test_commit_cannot_run_without_permission_manager(project):
    _, git, tools = project
    call = ToolCallBlock("x", "git_commit", {"paths":["a.txt"],"message":"skip"})
    result = await invoke_tool(tools, call, EventBus(), "run")
    assert result.error_type == "permission_denied"
    assert git("rev-list","--count","HEAD") == "1"


async def test_commit_cli_does_not_offer_permanent_approval(capsys):
    from myclaude.cli.commands.chat import ChatPrinter
    await ChatPrinter().handle({"type":"permission.requested", "tool_name":"git_commit",
                                "tool_use_id":"g", "param_preview":"diff goes here"})
    text = capsys.readouterr().out
    assert "diff goes here" in text and "always allow" not in text.lower()


async def test_commit_tui_shows_diff_without_permanent_approval():
    from myclaude.tui.app import MyClaudeTuiApp, PermissionSelect, PermissionBlock

    class LocalTui(MyClaudeTuiApp):
        def on_mount(self):
            pass

    app = LocalTui("127.0.0.1", 1)
    async with app.run_test() as pilot:
        app._handle_event({"type":"permission.requested", "tool_name":"git_commit",
                           "tool_use_id":"g", "param_preview":"note.txt\n-before\n+after"})
        await pilot.pause()
        block = app.query_one(PermissionBlock)
        assert "+after" in str(block.render())
        assert "Always allow" not in str(app.query_one(PermissionSelect).render())
        await pilot.press("a")
        await pilot.pause()
        assert "g" in app._pending_permission_blocks
