from __future__ import annotations

import asyncio

import pytest

from myclaude.core.events.bus import EventBus
from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.tools import BaseTool, ToolRegistry, ToolResult, invoke_tool
from myclaude.core.tools.builtin import BashTool, ReadFileTool, WriteFileTool
from myclaude.core.tools.errors import RateLimitedError


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    monkeypatch.setattr("myclaude.core.tools.invocation._RETRY_BASE_S", 0.0)


async def call(tool, bus, **params):
    registry = ToolRegistry()
    registry.register(tool)
    return await invoke_tool(registry, ToolCallBlock("t1", tool.name, params), bus, "r1")


class CounterTool(BaseTool):
    name = "counter"

    def __init__(self):
        self.count = 0

    async def invoke(self, params):
        self.count += 1
        return ToolResult(str(self.count))


async def test_failed_notification_preserves_success_without_repeating_tool(caplog):
    tool = CounterTool()
    bus = EventBus()

    async def broken_listener(event):
        if event.type == "tool.call_finished":
            raise RuntimeError("delivery failed")

    bus.subscribe(broken_listener)
    result = await call(tool, bus)

    assert tool.count == 1
    assert result == ToolResult("1")
    assert "tool.call_finished" in caplog.text


@pytest.mark.parametrize("tool, params, error", [
    (BashTool(), {"command": "echo test"}, "runtime_error"),
    (WriteFileTool(), {"path": "example", "content": "test"}, "rate_limited"),
    (CounterTool(), {}, "rate_limited"),
])
async def test_side_effecting_tools_are_not_retried(tool, params, error, monkeypatch):
    calls = 0

    async def fail_after_action(params):
        nonlocal calls
        calls += 1
        return ToolResult("action failed", is_error=True, error_type=error)

    monkeypatch.setattr(tool, "invoke", fail_after_action)
    result = await call(tool, EventBus(), **params)
    assert calls == 1
    assert result.is_error and result.error_type == error


@pytest.mark.parametrize("first_failure", [
    RateLimitedError("busy"),
    BlockingIOError("busy"),
    ToolResult("busy", is_error=True, error_type="transient_error"),
])
async def test_temporary_read_failure_does_not_finish_tool_early(first_failure):
    events = []
    bus = EventBus()

    async def record(event):
        events.append(event.type)

    class FlakyRead(ReadFileTool):
        failed_once = False

        async def invoke(self, params):
            if self.failed_once:
                return ToolResult("ok")
            self.failed_once = True
            if isinstance(first_failure, Exception):
                raise first_failure
            return first_failure

    bus.subscribe(record)
    assert await call(FlakyRead(), bus, path="example") == ToolResult("ok")
    assert events == ["tool.call_started", "tool.call_finished"]


@pytest.mark.parametrize("failure, error, attempts", [
    (RateLimitedError("busy"), "rate_limited", 3),
    (FileNotFoundError("missing"), "runtime_error", 1),
    (TimeoutError(), "timeout", 1),
])
async def test_final_failure_reports_actual_attempt_count(failure, error, attempts):
    class FailedRead(ReadFileTool):
        calls = 0

        async def invoke(self, params):
            self.calls += 1
            raise failure

    tool = FailedRead()
    bus = EventBus()
    failures = []

    async def record(event):
        if event.type == "tool.call_failed":
            failures.append(event.attempt)

    bus.subscribe(record)
    result = await call(tool, bus, path="example")
    assert result.is_error and result.error_type == error
    assert tool.calls == attempts
    assert failures == [attempts]


async def test_failed_notification_preserves_original_error():
    bus = EventBus()

    async def broken_listener(event):
        if event.type == "tool.call_failed":
            raise RuntimeError("delivery failed")

    bus.subscribe(broken_listener)
    result = await call(WriteFileTool(), bus, path="missing-content")
    assert result.is_error and result.error_type == "schema_error"


async def test_cancellation_is_propagated():
    class CancelledRead(ReadFileTool):
        async def invoke(self, params):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await call(CancelledRead(), EventBus(), path="example")
