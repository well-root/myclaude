import pytest

from myclaude.cli.commands.chat import ChatPrinter
from myclaude.core.config import myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.permissions import PermissionManager
from myclaude.core.runner import AgentRunner
from myclaude.core.task.manager import TaskManager
from myclaude.core.tools.invocation import invoke_tool
from myclaude.core.workspace import Workspace


@pytest.fixture
def registry(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    return AgentRunner(myclaudeconfig())._build_registry(
        TaskManager(tmp_path / "tasks"), workspace=Workspace(repo), max_steps=2
    )


async def call(registry, name, data, approval=None):
    bus = EventBus()
    manager = PermissionManager(timeout_s=1)
    if approval is not None:
        async def handle(event):
            if event.type == "permission.requested":
                manager.respond(event.tool_use_id, approval(event))
        bus.subscribe(handle)
    return await invoke_tool(registry, ToolCallBlock("id", name, data), bus, "run",
                             permission_manager=manager, session_id="session")


@pytest.mark.parametrize("tool,params", [
    ("write_file", {"content":"after\n"}),
])
async def test_diff_preview_is_shown_and_stale_writes_are_rejected(registry, tool, params, capsys):
    path = registry.workspace.root / "note.txt"
    path.write_text("before\n", encoding="utf8")
    prompts = []

    def approve(event):
        prompts.append(event.model_dump())
        path.write_text("newer content", encoding="utf8")
        return "allow_once"

    result = await call(registry, tool, {"path":"note.txt", **params}, approve)
    assert prompts and "-before" in prompts[0]["param_preview"]
    await ChatPrinter().handle(prompts[0])
    assert "+after" in capsys.readouterr().out
    assert result.is_error and path.read_text() == "newer content"
