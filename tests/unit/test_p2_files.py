from pathlib import Path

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


async def test_edit_exact_match_keeps_bom_and_crlf(registry):
    file = registry.workspace.root / "a.py"
    file.write_bytes(b"\xef\xbb\xbf# hi\r\nold\r\nline\r\n")
    result = await call(registry, "edit_file", {
        "path": "a.py", "old_string": "old\nline", "new_string": "new\ntext",
    }, lambda e: "allow_once")
    assert not result.is_error
    assert file.read_bytes() == b"\xef\xbb\xbf# hi\r\nnew\r\ntext\r\n"


async def test_edit_ambiguous_and_missing_text_fail_before_approval(registry):
    file = registry.workspace.root / "a.txt"
    file.write_text("one one", encoding="utf8")
    seen = []
    data = {"path":"a.txt", "old_string":"one", "new_string":"two"}
    for old in ("one", "missing", ""):
        result = await call(registry, "edit_file", {**data, "old_string":old},
                            lambda e: seen.append(e) or "allow_once")
        assert result.is_error
    assert not seen and file.read_text() == "one one"
    result = await call(registry, "edit_file", {**data, "replace_all":True}, lambda e: "allow_once")
    assert not result.is_error and file.read_text() == "two two"


@pytest.mark.parametrize("tool,params", [
    ("edit_file", {"old_string":"before", "new_string":"after"}),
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


async def test_denied_edit_does_not_modify_file_or_expose_credentials(registry):
    path = registry.workspace.root / "note.txt"
    path.write_text("password=private_marker\n")
    previews = []
    result = await call(registry, "edit_file", {
        "path":"note.txt", "old_string":"private_marker", "new_string":"new_marker",
    }, lambda e: previews.append(e.param_preview) or "deny_once")
    assert result.error_type == "permission_denied"
    assert previews and "private_marker" not in previews[0] and "new_marker" not in previews[0]
    assert path.read_text() == "password=private_marker\n"


@pytest.mark.parametrize("name,params", [
    ("edit_file", {"path":"secret.key", "old_string":"x", "new_string":"y"}),
    ("glob", {"path":"../", "pattern":"**/*"}),
    ("grep", {"path":".ssh", "pattern":"secret"}),
])
async def test_new_tools_refuse_protected_paths_before_prompt(registry, name, params):
    seen = []
    result = await call(registry, name, params, lambda e: seen.append(e) or "allow_once")
    assert result.error_type == "permission_denied" and not seen


async def test_read_pages_do_not_load_whole_files(registry, monkeypatch):
    file = registry.workspace.root / "page.txt"
    file.write_bytes("甲\n乙\n丙\n丁\n".encode())
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("whole-file read"))
    result = await call(registry, "read_file", {"path":"page.txt", "offset":2, "limit":2})
    assert not result.is_error and result.content.startswith("乙\n丙\n")
    assert "丁" not in result.content and "4" in result.content


async def test_paging_does_not_block_the_core_event_loop(registry, monkeypatch):
    import threading

    file = registry.workspace.root / "large.txt"
    file.write_bytes(b"line\n" * 20000)
    original = Path.open
    owner = threading.get_ident()
    readers = []

    def opened(path, *args, **kwargs):
        if path == file:
            readers.append(threading.get_ident())
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opened)
    result = await call(registry, "read_file", {"path":"large.txt", "offset":20000})
    assert result.content == "line\n" and readers and owner not in readers


async def test_read_long_line_continues_at_byte_boundary(registry):
    file = registry.workspace.root / "page.txt"
    file.write_bytes(("文"*200000+"end").encode())
    import re
    first = await call(registry, "read_file", {"path":"page.txt"})
    cursor = re.search(r"byte_offset=(\d+)", first.content)
    assert cursor and "\ufffd" not in first.content
    tail = await call(registry, "read_file", {"path":"page.txt", "byte_offset":int(cursor[1])})
    assert tail.content.endswith("end") and "\ufffd" not in tail.content
    assert first.content.count("文")+tail.content.count("文") == 200000


async def test_project_search_globs_filters_and_revalidates_index(registry):
    root = registry.workspace.root
    for name in ("a.py", "src/b.py", "src/msg.txt", "src/private.key", ".ssh/id", ".git/config",
                 "node_modules/bad.py", ".venv/internal.py"):
        file = root / name
        file.parent.mkdir(exist_ok=True)
        file.write_text("line\nFindMe\n", encoding="utf8")
    (root / "binary.bin").write_bytes(b"\0FindMe")
    (root / "alias.py").hardlink_to(root / "src/private.key")
    found = await call(registry, "glob", {"pattern":"**/*.py"})
    assert found.content.splitlines() == ["a.py", "src/b.py"]
    (root / "src/c.py").write_text("FindMe")
    again = await call(registry, "glob", {"pattern":"src/*.py"})
    assert "src/c.py" in again.content and "a.py" not in again.content
    rows = await call(registry, "grep", {"pattern":"findme", "ignore_case": True})
    assert len(rows.content.splitlines()) == 4
    assert "src/b.py:2:FindMe" in rows.content and "a.py:2:FindMe" in rows.content
    scoped = await call(registry, "grep", {"path":"src", "pattern":"FindMe", "glob":"*.py"})
    assert "src/c.py:1" in scoped.content and "msg.txt" not in scoped.content


async def test_search_is_bounded_and_refuses_escaping_patterns(registry):
    for i in range(4):
        (registry.workspace.root / f"item{i}").write_text("hello\n")
    limited = await call(registry, "grep", {"pattern":"hello","limit":2})
    assert limited.content.count(":1:hello") == 2 and "truncated" in limited.content
    assert (await call(registry, "glob", {"pattern":"../*"})).is_error


async def test_grep_continues_after_oversized_line(registry):
    (registry.workspace.root / "long.txt").write_bytes(b"a" * 90000 + b"\nmatch\n")
    result = await call(registry, "grep", {"pattern":"match"})
    assert "long.txt:2:match" in result.content
