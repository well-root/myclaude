import pytest

from myclaude.core.config import myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.types import LLMResponse, ToolCallBlock
from myclaude.core.runner import AgentRunner
from myclaude.core.session import SessionManager, SessionStore
from myclaude.core.task.manager import TaskManager
from myclaude.core.workspace import Workspace


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    return tmp_path


async def test_task_list_follows_chat_across_turns_and_forks(home):
    results = {}

    class Tasks:
        async def chat(self, *, messages, step, run_id, **kwargs):
            if step > 1:
                results[run_id] = messages[-1]["content"][0]["content"]
                return LLMResponse("end_turn", text="ok")
            action = {
                "create": ("task_create", {"subject": "review changes"}),
                "finish": ("task_update", {"task_id": 1, "status": "completed"}),
            }.get(run_id, ("task_list", {}))
            return LLMResponse("tool_use", [ToolCallBlock(run_id, *action)])

    store = SessionStore(home / "sessions")
    sm = SessionManager(store, lambda: AgentRunner(myclaudeconfig(), provider=Tasks()), EventBus())
    first = await sm.create("chat")
    other = await sm.create("chat")
    await sm.seed_message(first.id, "create", run_id="create")
    await sm.seed_message(first.id, "list", run_id="second")
    await sm.seed_message(other.id, "list", run_id="other")
    assert "review changes" in results["second"]
    assert "review changes" not in results["other"]
    await sm.close(first.id)
    fork = await sm.create("chat")
    store.restore_chat(Workspace(), first.id, fork.id)
    await sm.seed_message(fork.id, "finish", run_id="finish")
    await sm.seed_message(fork.id, "list", run_id="copied")
    assert "[x] #1" in results["copied"]
    assert TaskManager(store.session_dir(first.id) / ".tasks").get(1).status == "pending"


async def test_fork_rejects_hardlinked_task_before_copying(home):
    store = SessionStore(home / "sessions")
    sm = SessionManager(store, lambda: None, EventBus())
    source, target = await sm.create("chat"), await sm.create("chat")
    store.append_message(source.id, "user", "old")
    await sm.close(source.id)
    directory = store.session_dir(source.id) / ".tasks"
    directory.mkdir(exist_ok=True)
    sample = home / "private.txt"
    sample.write_text("sample")
    (directory / "task_1.json").hardlink_to(sample)
    with pytest.raises(ValueError):
        store.restore_chat(Workspace(), source.id, target.id)
    assert store.read_messages(target.id) == []


@pytest.mark.parametrize("status", ["in_progress", "completed"])
def test_unmet_dependency_blocks_status_change(home, status):
    tasks = TaskManager(home)
    tasks.create("A")
    tasks.create("B", blocked_by=[1])
    with pytest.raises(ValueError):
        tasks.update(2, status=status)
    assert tasks.get(2).status == "pending"


def test_dependency_cycle_fails_without_mutation(home):
    tasks = TaskManager(home)
    tasks.create("A")
    tasks.create("B", blocked_by=[1])
    tasks.create("C", blocked_by=[2])
    with pytest.raises(ValueError):
        tasks.update(1, add_blocked_by=[3])
    assert tasks.get(1).blocked_by == []


def test_failed_completion_does_not_unblock_dependents(home):
    tasks = TaskManager(home)
    tasks.create("A")
    tasks.create("B", blocked_by=[1])
    with pytest.raises(ValueError):
        tasks.update(1, status="completed", add_blocked_by=[99])
    assert tasks.get(2).blocked_by == [1]
    tasks.update(1, status="completed")
    assert tasks.create("C", blocked_by=[1]).blocked_by == []
    with pytest.raises(ValueError):
        tasks.update(1, status="pending")
