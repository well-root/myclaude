"""Join independent foreground workers in request order."""
import asyncio
import json
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.tools.base import BaseTool, ToolResult
from myclaude.core.tools.invocation import invoke_tool


class Work(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    description: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=16000)
    subagent_type: Literal["executor", "planner", "reviewer"] = "executor"


class Group(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tasks: list[Work] = Field(min_length=2, max_length=8)


class ParallelAgentsTool(BaseTool):
    name = "parallel_agents"
    description = ("Run independent subtasks concurrently and return ordered results. "
                   "Assign disjoint files. Each worker requires spawn_agent permission.")
    params_model = Group
    input_schema = Group.model_json_schema()

    def __init__(self, registry, bus, run_id, sid, permissions, scheduler):
        self.registry, self.bus = registry, bus
        self.run_id, self.sid = run_id, sid
        self.permissions, self.scheduler = permissions, scheduler

    async def invoke(self, params):
        group = Group.model_validate(params)
        local = asyncio.Semaphore(self.scheduler.limits.background_per_session)

        async def worker(item):
            async with local, self.scheduler.workers:
                call = ToolCallBlock("worker-" + uuid4().hex, "spawn_agent", item.model_dump())
                result = await invoke_tool(
                    self.registry, call, self.bus, self.run_id,
                    permission_manager=self.permissions, session_id=self.sid)
                return {"task": item.description, "failed":result.is_error,
                        "result":result.content[:3600]}

        async with asyncio.TaskGroup() as pending:
            tasks = [pending.create_task(worker(item)) for item in group.tasks]
        rows = [task.result() for task in tasks]
        failed = any(row["failed"] for row in rows)
        return ToolResult(json.dumps(rows, ensure_ascii=False), failed, "worker_failed" if failed else None)
