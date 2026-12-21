import asyncio
import json

import pytest

from myclaude.core.bus.events import LLMTokenEvent
from myclaude.core.config import myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.types import LLMResponse, ToolCallBlock
from myclaude.core.runner import AgentRunner
from myclaude.core.session import SessionManager, SessionStore


def read_log(directory):
    return [
        json.loads(line)
        for line in (directory / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]


async def test_overlapping_sessions_keep_logs_and_extra_handlers_separate(tmp_path):
    bus = EventBus()
    store = SessionStore(tmp_path)
    barrier = asyncio.Barrier(2)
    observed = []
    local = {"a": [], "b": []}

    async def observe(event):
        observed.append(event)

    class Provider:
        async def chat(self, *, bus, run_id, **kwargs):
            await asyncio.wait_for(barrier.wait(), 5)
            await bus.publish(LLMTokenEvent(run_id=run_id, token=run_id, ts="t"))
            return LLMResponse("end_turn", text="ok")

    def runner(name):
        async def record(event):
            local[name].append(event.run_id)

        config = myclaudeconfig()
        config.trace.include_llm_payload = True  # Check isolation of explicitly logged tokens.
        return AgentRunner(config, bus=bus, provider=Provider(), extra_handlers=[record])

    bus.subscribe(observe)
    manager = SessionManager(store, lambda: runner("a"), bus)
    a = await manager.create("chat")
    b = await manager.create("chat")
    await asyncio.gather(
        runner("a").run_and_capture("first", run_id="a", session=a, store=store),
        runner("b").run_and_capture("second", run_id="b", session=b, store=store),
    )
    for rid, session in [("a", a), ("b", b)]:
        rows = read_log(store.runs_dir(session.id) / rid)
        assert {row["run_id"] for row in rows} == {rid}
        assert {row["session_id"] for row in rows} == {session.id}
        assert [row["token"] for row in rows if row["type"] == "llm.token"] == [rid]
        assert set(local[rid]) == {rid}

    assert sorted(e.token for e in observed if e.type == "llm.token") == ["a", "b"]
    assert bus.subscriber_count == 1


@pytest.mark.parametrize("background", [False, True])
async def test_subagent_events_have_their_own_log_and_reach_session_once(tmp_path, background):
    store = SessionStore(tmp_path)
    bus = EventBus()
    observed = []
    parent_done = asyncio.Event()
    child_done = asyncio.Event()

    async def observe(event):
        observed.append(event)
        if event.type == "subagent.finished":
            child_done.set()

    class Provider:
        async def chat(self, *, bus, run_id, step, **kwargs):
            if run_id == "parent" and step == 1:
                return LLMResponse("tool_use", tool_calls=[ToolCallBlock(
                    "spawn", "spawn_agent", {
                        "prompt": "child", "description": "inspect", "run_in_background": background,
                    }
                )])
            if background and run_id != "parent":
                await asyncio.wait_for(parent_done.wait(), 5)
            await bus.publish(LLMTokenEvent(run_id=run_id, token="ok", ts="t"))
            return LLMResponse("end_turn", text="ok")

    bus.subscribe(observe)
    manager = SessionManager(
        store, lambda: AgentRunner(myclaudeconfig(), bus=bus, provider=Provider()), bus
    )
    session = await manager.create("chat")
    await manager.seed_message(session.id, "go", run_id="parent")
    parent_done.set()
    await asyncio.wait_for(child_done.wait(), 5)
    child, = [e.run_id for e in observed if e.type == "subagent.started"]
    order = ["parent", child] if background else [child, "parent"]
    assert [e.run_id for e in observed if e.type == "llm.token"] == order
    for rid in ("parent", child):
        rows = read_log(store.runs_dir(session.id) / rid)
        assert {row["run_id"] for row in rows} == {rid}
        assert {row["session_id"] for row in rows} == {session.id}
    assert [e.parent_run_id for e in observed if e.type.startswith("subagent.")] == [
        "parent", "parent"
    ]
