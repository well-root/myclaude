from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

from myclaude.core.agents.loader import AgentProfile, AgentProfileLoader
from myclaude.core.bus.events import SubagentFinishedEvent, SubagentStartedEvent
from myclaude.core.context import ExecutionContext
from myclaude.core.events.bus import EventBus
from myclaude.core.events.writer import EventWriter
from myclaude.core.loop import AgentLoop
from myclaude.core.runs import new_run_id
from myclaude.core.subagent.registry import BackgroundTaskRegistry
from myclaude.core.tools.base import BaseTool, ToolResult
from myclaude.core.tools.builtin.bash import BashTool
from myclaude.core.tools.builtin.list_dir import ListDirTool
from myclaude.core.tools.builtin.read_file import ReadFileTool
from myclaude.core.tools.builtin.task_create import TaskCreateTool
from myclaude.core.tools.builtin.task_get import TaskGetTool
from myclaude.core.tools.builtin.task_list import TaskListTool
from myclaude.core.tools.builtin.task_update import TaskUpdateTool
from myclaude.core.tools.builtin.write_file import EditFileTool, WriteFileTool
from myclaude.core.tools.builtin.search import GlobTool, GrepTool
from myclaude.core.tools.registry import ToolRegistry, READ_ONLY
from myclaude.core.tools.builtin.repo_map import RepoMapTool
from myclaude.core.session.checkpoints import current_actor, current_turn
from myclaude.core.workspace import Workspace
from myclaude.core.config import ShellConfig
from myclaude.core.resources import Scheduler

if TYPE_CHECKING:
    from myclaude.core.llm.base import LLMProvider
    from myclaude.core.permissions.manager import PermissionManager

def _now() -> str:
    return datetime.now(UTC).isoformat()


class SpawnAgentParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    description: str
    prompt: str
    run_in_background: bool = False
    subagent_type: str = ""


class SpawnAgentTool(BaseTool):
    name = "spawn_agent"
    description = (
        "Spawn an isolated sub-agent to handle a self-contained sub-task. "
        "The sub-agent starts with a clean context containing only the provided prompt — "
        "it does not inherit the current conversation history. "
        "Use run_in_background=true to run in parallel; retrieve result later with agent_result."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "3-5 word task description shown in progress display",
            },
            "prompt": {
                "type": "string",
                "description": (
                    "Complete task description including all context the sub-agent needs. "
                    "The sub-agent cannot see the parent conversation, so be explicit."
                ),
            },
            "run_in_background": {
                "type": "boolean",
                "description": "When true, returns immediately with a run_id; use agent_result to poll.",
            },
            "subagent_type": {
                "type": "string",
                "description": "Agent role profile (planner/executor/reviewer). Leave empty for default.",
            },
        },
        "required": ["description", "prompt"],
    }
    params_model = SpawnAgentParams


    def __init__(
            self,
            provider:LLMProvider,
            parent_bus:EventBus,
            parent_run_id:str,
            permission_manager:PermissionManager|None,
            max_steps:int,
            task_registry:BackgroundTaskRegistry,
            runs_dir:Path,
            session_id:str,
            depth:int=0,
            workspace: Workspace | None = None,
            stop_requested: asyncio.Event | None = None,
            include_payload: bool = False,
            root_run_id: str | None = None,
            scheduler: Scheduler | None = None,
            shell: ShellConfig | None = None,
    )->None:
        self._workspace = workspace or Workspace()
        self._stop_requested = stop_requested
        self._include_payload = include_payload
        self._provider = provider
        self._parent_bus = parent_bus
        self._parent_run_id = parent_run_id
        self._root_run_id = root_run_id or parent_run_id
        self._scheduler, self._shell = scheduler, shell
        self._permission_manager = permission_manager
        self._max_steps = max_steps
        self._task_registry = task_registry
        self._runs_dir = runs_dir
        self._session_id = session_id
        self._depth = depth




    #派出子angent 完成响应任务 然后返回给父类
    async def invoke(self,params:dict[str,object]) ->ToolResult:
        p=SpawnAgentParams.model_validate(params)

        if self._depth>=2:
            return ToolResult(
                content="Subagent nesting limit (2) reached; cannot spawn further subagents.",
                is_error=True,
                error_type="runtime_error",
            )

        profile:AgentProfile|None=None
        if p.subagent_type:
            profile = AgentProfileLoader(self._workspace).load(p.subagent_type)
            if p.subagent_type.casefold() == "reviewer":
                profile = profile or AgentProfile("reviewer", "", "Read-only review")
                profile.allowed_tools = sorted(READ_ONLY.intersection(profile.allowed_tools or READ_ONLY))

        if p.run_in_background and self._scheduler:
            limits = self._scheduler.limits
            if (self._task_registry.running() >= limits.background
                    or self._task_registry.running(self._session_id) >= limits.background_per_session):
                return ToolResult("Background agent limit reached", is_error=True, error_type="busy")
        child_run_id=new_run_id()
        child_context=ExecutionContext(
            run_id=child_run_id,
            goal=p.prompt,
            max_steps=self._max_steps,
            system_prompt_override=profile.system_prompt if profile else None,
        )

        child_bus = EventBus(parent=self._parent_bus, session_id=self._session_id)

        child_registry = self._build_child_registry(child_bus, child_run_id, profile)
        child_loop = AgentLoop(
            self._provider,
            child_registry,
            child_bus,
            permission_manager=self._permission_manager,
            session_id=self._session_id,
        )

        run = self._run_child(child_loop, child_context, child_bus, p.description)
        if p.run_in_background:
            task = asyncio.create_task(run)
            if turn := current_turn.get():
                turn.track(task)
            self._task_registry.register(child_run_id, task, child_context, session_id=self._session_id, root_run_id=self._root_run_id)
            return ToolResult(
                content=(
                    f"Subagent started in background. run_id={child_run_id}. "
                    f"Use agent_result(run_id='{child_run_id}') to retrieve result."
                )
            )

        await run
        if child_context.status == "success":
            return ToolResult(
                content=child_context.result or "Subagent completed with no text output."
            )
        return ToolResult(
            content=(
                    child_context.result
                    or f"Subagent failed (status={child_context.status}, reason={child_context.reason})"
            ),
            is_error=True,
            error_type="runtime_error",
        )

    # 前台与后台子代理共享事件边界，所有事件先落入子代理日志再向上转发。
    async def _run_child(
        self,
        loop: AgentLoop,
        context: ExecutionContext,
        bus: EventBus,
        description: str,
    ) -> None:
        run_id = context.run_id
        path = self._runs_dir / run_id / "events.jsonl"
        async with EventWriter(path, run_id=run_id, include_payload=self._include_payload) as writer:
            writer.subscribe(bus)
            await bus.publish(SubagentStartedEvent(
                run_id=run_id, parent_run_id=self._parent_run_id,
                description=description, ts=_now(),
            ))
            try:
                actor = current_actor.set(run_id)
                try:
                    await loop.run(context)
                    turn = current_turn.get()
                    if turn and run_id in turn.conflicts:
                        context.result += "\nFile conflict: another agent wrote the same path."
                        context.mark_failure("file_conflict")
                finally:
                    current_actor.reset(actor)
            except asyncio.CancelledError:
                context.mark_failure("cancelled")
                raise
            except Exception:
                context.mark_failure("subagent_error")
                raise
            finally:
                await bus.publish(SubagentFinishedEvent(
                    run_id=run_id, parent_run_id=self._parent_run_id,
                    status=context.status, ts=_now(),
                ))

    # 构造子 registry；基于角色配置过滤工具，深度允许时注册嵌套 SpawnAgentTool
    def _build_child_registry(
            self,
            child_bus: EventBus,
            child_run_id: str,
            profile: AgentProfile | None,
    ) -> ToolRegistry:
        from myclaude.core.task.manager import TaskManager

        allowed: set[str] | None = (
            set(profile.allowed_tools) if profile and (profile.allowed_tools or profile.name.casefold() == "reviewer") else None
        )

        def _allowed(name: str) -> bool:
            return allowed is None or name in allowed

        registry = ToolRegistry(self._workspace, stop_requested=self._stop_requested)
        for tool_type in (ReadFileTool, BashTool, WriteFileTool, EditFileTool, ListDirTool, GlobTool, GrepTool, RepoMapTool):
            if tool_type is BashTool:
                t = BashTool(self._workspace, shell=self._shell, scheduler=self._scheduler)
            else:
                t = tool_type(self._workspace)
            if _allowed(t.name):
                registry.register(t)

        child_task_manager = TaskManager(self._runs_dir / child_run_id / ".tasks")
        for t in [
            TaskCreateTool(child_task_manager),
            TaskUpdateTool(child_task_manager),
            TaskListTool(child_task_manager),
            TaskGetTool(child_task_manager),
        ]:
            if _allowed(t.name):
                registry.register(t)

        if self._depth < 2:
            nested = SpawnAgentTool(
                provider=self._provider,
                parent_bus=child_bus,
                parent_run_id=child_run_id,
                permission_manager=self._permission_manager,
                max_steps=self._max_steps,
                task_registry=self._task_registry,
                runs_dir=self._runs_dir,
                session_id=self._session_id,
                depth=self._depth + 1,
                workspace=self._workspace,
                stop_requested=registry.stop_requested,
                include_payload=self._include_payload,
                root_run_id=self._root_run_id,
                scheduler=self._scheduler, shell=self._shell,
            )
            if _allowed("spawn_agent"):
                registry.register(nested)
            if _allowed("agent_result"):
                registry.register(AgentResultTool(self._task_registry, session_id=self._session_id))

        return registry

class AgentResultParams(BaseModel):
    run_id: str

# 查询后台 subagent 的执行状态和最终结果
class AgentResultTool(BaseTool):
    name = "agent_result"
    description = (
        "Retrieve the result of a background sub-agent previously started with spawn_agent. "
        "Returns 'still running' if the sub-agent has not yet completed."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "run_id": {
                "type": "string",
                "description": "The run_id returned by spawn_agent(run_in_background=true)",
            },
        },
        "required": ["run_id"],
    }
    params_model = AgentResultParams

    # 初始化，持有共享的后台任务注册表
    def __init__(self, task_registry: BackgroundTaskRegistry, *, session_id: str = "") -> None:
        self._task_registry = task_registry
        self._session_id = session_id

    # 查询指定 run_id 的后台任务状态，返回结果或错误
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = AgentResultParams.model_validate(params)
        return self._task_registry.result(self._session_id, p.run_id)
