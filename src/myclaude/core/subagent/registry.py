"""Running children own live contexts. Completed children keep bounded results."""
from __future__ import annotations

import asyncio
from collections import OrderedDict

from myclaude.core.context import ExecutionContext
from myclaude.core.tools.base import ToolResult


Key = tuple[str, str]


class BackgroundTaskRegistry:
    def __init__(self) -> None:
        self._roots: dict[Key, str] = {}
        self._tasks: dict[Key, tuple[asyncio.Task, ExecutionContext]] = {}
        self._results: OrderedDict[Key, ToolResult] = OrderedDict()

    def register(self, run_id: str, task: asyncio.Task, context: ExecutionContext,
                 *, session_id: str = "", root_run_id: str = "") -> None:
        key = session_id, run_id
        self._roots[key] = root_run_id
        self._tasks[key] = task, context
        self._results.pop(key, None)
        task.add_done_callback(lambda done: self._finish(key, done))

    def _finish(self, key: Key, task: asyncio.Task) -> None:
        entry = self._tasks.get(key)
        if not entry or entry[0] is not task:
            return
        _, context = self._tasks.pop(key)
        if task.cancelled():
            result = ToolResult("Subagent was cancelled.", True, "cancelled")
        elif (exc := task.exception()) is not None:
            result = ToolResult(f"Subagent failed ({type(exc).__name__})", True, "runtime_error")
        elif context.status == "failed":
            result = ToolResult(f"Subagent failed: {context.reason}", True, "runtime_error")
        else:
            text = context.result or "Subagent completed with no text result."
            result = ToolResult(text if len(text) <= 32768 else text[:32768] + "\n[truncated]")
        self._results[key] = result
        own = [k for k in self._results if k[0] == key[0]]
        if len(own) > 64:
            self._forget(own[0])
        if len(self._results) > 256:
            self._forget(next(iter(self._results)))

    def _forget(self, key: Key) -> None:
        self._results.pop(key, None)
        self._roots.pop(key, None)

    def get(self, run_id: str, *, session_id: str = ""):
        return self._tasks.get((session_id, run_id))

    def result(self, session_id: str, run_id: str) -> ToolResult:
        key = session_id, run_id
        if entry := self._tasks.get(key):
            if not entry[0].done():
                return ToolResult("still running")
            self._finish(key, entry[0])
        if key not in self._results:
            return ToolResult(f"Unknown run_id: {run_id} (missing or expired)", True, "runtime_error")
        return self._results[key]

    def running(self, session_id: str | None = None) -> int:
        return sum(not task.done() for (sid, _), (task, _) in self._tasks.items()
                   if session_id is None or sid == session_id)

    def all(self) -> list[tuple[asyncio.Task, ExecutionContext]]:
        return list(self._tasks.values())

    async def cancel_session(self, session_id: str) -> None:
        await self._cancel([k for k in self._roots if k[0] == session_id])

    async def cancel_run(self, sid: str, rid: str) -> None:
        await self._cancel([k for k, parent in self._roots.items() if k[0] == sid and parent == rid])

    async def _cancel(self, keys: list[Key]) -> None:
        tasks = []
        for key in keys:
            self._forget(key)
            if entry := self._tasks.pop(key, None):
                entry[0].cancel()
                tasks.append(entry[0])
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def cancel_all(self) -> None:
        await self._cancel(list(self._roots))
