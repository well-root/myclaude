from __future__ import annotations

import json

import pytest

from myclaude.core.bus.events import (
    LLMTokenEvent,
    RunFinishedEvent,
    SessionClosedEvent,
    RunStartedEvent,
    StepStartedEvent,
    ToolCallStartedEvent,
)
from myclaude.core.transport.ipc_broadcaster import (
    IpcEventBroadcaster,
)


class FakeWriter:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.chunks: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        if self.fail:
            raise ConnectionResetError("boom")
        self.chunks.append(data)

    async def drain(self) -> None:
        if self.fail:
            raise ConnectionResetError("boom")

    def get_extra_info(self, *args, **kwargs):
        return ("127.0.0.1", 12345)

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


def _events(writer: FakeWriter) -> list[dict]:
    raw = b"".join(writer.chunks)
    return [
        json.loads(line)["event"]
        for line in raw.splitlines()
        if line
    ]


@pytest.mark.asyncio
async def test_topic_filter() -> None:
    broadcaster = IpcEventBroadcaster()
    writer = FakeWriter()
    broadcaster.subscribe(writer, ["run.*"])

    await broadcaster.handle(
        RunStartedEvent(run_id="r1", goal="g", ts="t")
    )
    await broadcaster.handle(
        StepStartedEvent(run_id="r1", step=1, ts="t")
    )

    events = _events(writer)
    assert len(events) == 1
    assert events[0]["type"] == "run.started"


@pytest.mark.asyncio
async def test_scope_filter() -> None:
    broadcaster = IpcEventBroadcaster()
    writer = FakeWriter()
    broadcaster.subscribe(writer, ["run.*"], scope="run:r2")

    await broadcaster.handle(
        RunStartedEvent(run_id="r1", goal="g", ts="t")
    )
    await broadcaster.handle(
        RunStartedEvent(run_id="r2", goal="g", ts="t")
    )

    events = _events(writer)
    assert len(events) == 1
    assert events[0]["run_id"] == "r2"


@pytest.mark.asyncio
async def test_two_subscribers_both_receive() -> None:
    broadcaster = IpcEventBroadcaster()
    w1 = FakeWriter()
    w2 = FakeWriter()
    broadcaster.subscribe(w1, ["run.*"])
    broadcaster.subscribe(w2, ["run.*"])

    await broadcaster.handle(
        RunStartedEvent(run_id="r1", goal="g", ts="t")
    )

    assert len(_events(w1)) == 1
    assert len(_events(w2)) == 1


@pytest.mark.asyncio
async def test_unsubscribe() -> None:
    broadcaster = IpcEventBroadcaster()
    writer = FakeWriter()
    broadcaster.subscribe(writer, ["run.*"])
    broadcaster.unsubscribe(writer)

    await broadcaster.handle(
        RunStartedEvent(run_id="r1", goal="g", ts="t")
    )

    assert _events(writer) == []


@pytest.mark.asyncio
async def test_dead_connection_is_removed() -> None:
    broadcaster = IpcEventBroadcaster()
    writer = FakeWriter(fail=True)
    broadcaster.subscribe(writer, ["run.*"])

    await broadcaster.handle(
        RunStartedEvent(run_id="r1", goal="g", ts="t")
    )

    assert broadcaster.subscriptions == []


@pytest.mark.asyncio
async def test_tool_topic_matches_tool_events() -> None:
    broadcaster = IpcEventBroadcaster()
    writer = FakeWriter()
    broadcaster.subscribe(writer, ["tool.*"])

    await broadcaster.handle(
        ToolCallStartedEvent(
            run_id="r1",
            tool_use_id="t1",
            tool_name="read_file",
            params={"path": "README.md"},
            ts="t",
        )
    )

    events = _events(writer)
    assert len(events) == 1
    assert events[0]["type"] == "tool.call_started"


async def test_session_scope_receives_own_tokens_and_session_events_only():
    broadcaster = IpcEventBroadcaster()
    writer = FakeWriter()
    broadcaster.subscribe(writer, ["llm.*", "session.*"], "session:a")
    for sid in ("a", "b"):
        await broadcaster.handle(LLMTokenEvent(
            run_id="r-" + sid, token=sid, session_id=sid, ts="t"
        ))
        await broadcaster.handle(SessionClosedEvent(session_id=sid, ts="t"))
    assert [(e["type"], e["session_id"]) for e in _events(writer)] == [
        ("llm.token", "a"), ("session.closed", "a")
    ]


async def test_live_subscriptions_expire_even_if_end_event_was_not_requested():
    broadcaster = IpcEventBroadcaster()
    writer = FakeWriter()
    for scope in ("session:a", "run:r1", "session:b"):
        broadcaster.subscribe(writer, ["llm.token"], scope)
    broadcaster.subscribe(writer, ["llm.token"], "session:b")
    await broadcaster.handle(LLMTokenEvent(
        session_id="a", run_id="r1", token="one", ts="t"
    ))
    assert len(_events(writer)) == 1
    await broadcaster.handle(RunFinishedEvent(
        session_id="a", run_id="r1", status="success", steps=1, ts="t"
    ))
    await broadcaster.handle(SessionClosedEvent(session_id="a", ts="t"))
    assert [sub.scope for sub in broadcaster.subscriptions] == ["session:b"]


async def test_replay_filters_mixed_legacy_logs_and_never_reissues_approvals(tmp_path, monkeypatch):
    from myclaude.core.app import coreAPP

    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "runs" / "r1"
    directory.mkdir(parents=True)
    rows = [
        {"type": "llm.token", "run_id": "r1", "token": "wanted"},
        {"type": "llm.token", "run_id": "r2", "token": "other"},
        {"type": "session.closed", "session_id": "other"},
        {"type": "permission.requested", "run_id": "r1"},
        {"type": "step.started", "run_id": "r1"},
    ]
    (directory / "events.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows), encoding="utf-8"
    )
    writer = FakeWriter()
    count = await coreAPP().replay_events("r1", writer, ["llm.*", "permission.*", "session.*"])
    assert count == 1
    assert _events(writer) == [rows[0]]


async def test_unreachable_approval_is_denied_even_with_global_monitor():
    import asyncio
    from myclaude.core.events.bus import EventBus
    from myclaude.core.llm.types import ToolCallBlock
    from myclaude.core.permissions.manager import PermissionManager
    from myclaude.core.tools import ToolRegistry, invoke_tool
    from myclaude.core.tools.builtin import WriteFileTool

    broadcaster = IpcEventBroadcaster()
    monitor = FakeWriter()
    broadcaster.subscribe(monitor, ["permission.*"], "global")
    broadcaster.subscribe(FakeWriter(fail=True), ["permission.*"], "session:a")
    bus = EventBus()
    bus.subscribe(broadcaster.handle)
    permissions = PermissionManager(timeout_s=0)
    registry = ToolRegistry()
    registry.register(WriteFileTool())
    call = ToolCallBlock("t", "write_file", {"path": "unused", "content": "demo"})
    result = await asyncio.wait_for(invoke_tool(
        registry, call, bus, "r1", permission_manager=permissions, session_id="a"
    ), timeout=1)
    assert result.error_type == "permission_denied"
    assert permissions.pending == {}
    assert not any(e["type"] == "permission.requested" for e in _events(monitor))
