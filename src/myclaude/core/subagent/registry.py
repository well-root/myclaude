from __future__ import annotations
import asyncio
from myclaude.core.context import ExecutionContext

#管理subagent的周期
class BackgroundTaskRegistry:
    def __init__(self)->None:
        self._roots: dict[tuple[str,str], str] = {}
        self._tasks: dict[tuple[str, str], tuple[asyncio.Task[None], ExecutionContext]] = {}



    def register(
            self,
            run_id:str,
            task:asyncio.Task[None],
            context:ExecutionContext,
            *,
            session_id: str = "",
            root_run_id: str = "",
    )->None:
        self._roots[session_id, run_id] = root_run_id
        self._tasks[session_id, run_id] = (task, context)


    #查询任务和上下文
    def get(self, run_id: str, *, session_id: str = "") -> tuple[asyncio.Task, ExecutionContext] | None:
        return self._tasks.get((session_id, run_id))


    def running(self, session_id: str | None = None) -> int:
        return sum(not task.done() for (sid, _), (task, _) in self._tasks.items()
                   if session_id is None or sid == session_id)

    def all(self)->list[tuple[asyncio.Task[None],ExecutionContext]]:
        return list(self._tasks.values())

    async def cancel_session(self, session_id: str) -> None:
        """Drop finished results too. A sibling session may use the same run ID."""
        keys = [key for key in self._tasks if key[0] == session_id]
        await self._cancel(keys)

    async def cancel_run(self, sid: str, rid: str) -> None:
        await self._cancel([k for k, parent in self._roots.items() if k[0] == sid and parent == rid])

    async def _cancel(self, keys: list[tuple[str, str]]) -> None:
        for key in keys:
            self._roots.pop(key, None)
        tasks = [self._tasks.pop(key)[0] for key in keys]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    #取消列出的所有日内瓦
    async def cancel_all(self)->None:
        for task,_context in list(self._tasks.values()):
            if not task.done():
                task.cancel()

        for task,_context in list(self._tasks.values()):
            if task.cancelled():
                continue
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
