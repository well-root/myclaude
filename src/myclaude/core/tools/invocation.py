"""校验参数、审批并执行工具，将执行错误转换为 ToolResult。"""

from __future__ import annotations
import asyncio
import logging
import time
from datetime import datetime,UTC
from typing import TYPE_CHECKING,Any
from pydantic import ValidationError
from myclaude.core.bus.events import (
    PermissionDeniedEvent,
    PermissionGrantedEvent,
    PermissionRequestedEvent,
    ToolCallFailedEvent,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,

)
from myclaude.core.events.bus import EventBus
from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.permissions.policy import blocked_file_request
from myclaude.core.tools.base import ReviewedTool, ToolResult
from myclaude.core.tools.registry import ToolRegistry
from myclaude.core.tools.errors import RateLimitedError

if TYPE_CHECKING:
    from myclaude.core.permissions.manager import PermissionManager

logger = logging.getLogger(__name__)
_DEFAULT_TIMEOUT: float = 120.0
_RETRY_BASE_S: float = 2.0  # 退避基数；测试里 monkeypatch 为 0
_RETRYABLE = frozenset({"transient_error", "rate_limited"})


def _now()->str:
    return datetime.now(UTC).isoformat()


async def _publish_outcome(
    bus: EventBus, event: ToolCallFinishedEvent | ToolCallFailedEvent
) -> None:
    # 工具已有确定结果。通知失败不能改变结果或触发工具重试。
    try:
        await bus.publish(event)
    except Exception as exc:
        logger.error(
            "Failed to deliver %s run_id=%s tool_use_id=%s error=%s",
            event.type, event.run_id, event.tool_use_id, type(exc).__name__,
        )


async def _fail(
        bus: EventBus,
        run_id:str,
        tool_call:ToolCallBlock,
        error_type:str,
        error_message:str,
        elapsed_ms:int,
        *,
        attempt: int = 1,
)->ToolResult:
    await _publish_outcome(
        bus,
        ToolCallFailedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            error_type=error_type,
            error_msg=error_message,
            elapsed_ms=elapsed_ms,
            attempt=attempt,
            ts=_now(),
        )
    )
    return ToolResult(content=error_message,is_error=True,error_type=error_type)

#校验参数返回toolresult
async def invoke_tool(
        registry: ToolRegistry,
        tool_call:ToolCallBlock,
        bus:EventBus,
        run_id:str,
        timeout:float=_DEFAULT_TIMEOUT,
        *,
        permission_manager:PermissionManager|None=None,
        session_id:str="",
)->ToolResult:
    t0=time.monotonic()
    blocked = blocked_file_request(tool_call.name, tool_call.input, registry.workspace)

    await bus.publish(
        ToolCallStartedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            params={} if blocked else dict(tool_call.input),
            ts=_now(),
        )
    )

    def elapsed()->int:
        return int((time.monotonic() - t0) * 1000)

    if registry.stop_requested.is_set():
        return await _fail(bus, run_id, tool_call, "cancelled", "Client disconnected", elapsed())
    if blocked:
        return await _fail(bus, run_id, tool_call, "permission_denied",
                           "Workspace policy forbids access to this path.", elapsed())

    tool=registry.get(tool_call.name)
    if tool is None:
        return await _fail(
            bus,run_id,tool_call,
            "runtime_error", f"unknown tool: {tool_call.name}", elapsed(),
        )

    # 第一道关：pydantic 参数校验。参数格式错不是权限问题，直接回给 LLM 修正。
    if tool.params_model is not None:
        try:
            tool.params_model.model_validate(dict(tool_call.input))
        except ValidationError as exc:
            return await _fail(
                bus, run_id, tool_call,
                "schema_error", str(exc), elapsed(),
            )

    action = None
    if isinstance(tool, ReviewedTool) and permission_manager is not None:
        if permission_manager.evaluate(
            tool.name, tool_call.input, session_id, workspace=registry.workspace
        ) == "deny":
            return await _fail(bus, run_id, tool_call, "permission_denied",
                               "Operation not authorized", elapsed())
        try:
            action = await asyncio.wait_for(tool.prepare(dict(tool_call.input)), timeout)
        except PermissionError:
            return await _fail(bus, run_id, tool_call, "permission_denied", "Access denied", elapsed())
        except (ValueError, OSError, RuntimeError) as exc:
            return await _fail(bus, run_id, tool_call, "runtime_error", str(exc), elapsed())

    # 第二道关：权限审批
    if permission_manager is not None:
        async def _emit_permission(raw: dict[str, Any]) -> None:
            if action is not None:
                raw["param_preview"] = action.preview
                raw["params"] = {k: v for k, v in raw["params"].items() if k in ("path", "paths")}
            await bus.publish(PermissionRequestedEvent(**raw, run_id=run_id))

        allowed, decision = await permission_manager.check_and_wait(
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            params=dict(tool_call.input),
            session_id=session_id,
            event_emitter=_emit_permission,
            workspace=registry.workspace,
        )
        if allowed:
            if decision not in ("auto_allow",):
                await bus.publish(
                    PermissionGrantedEvent(
                        run_id=run_id,
                        tool_use_id=tool_call.id,
                        decision=decision,
                        ts=_now(),
                    )
                )
        else:
            if decision != "auto_deny":
                await bus.publish(
                    PermissionDeniedEvent(
                        run_id=run_id,
                        tool_use_id=tool_call.id,
                        decision=decision,
                        ts=_now(),
                    )
                )
            return await _fail(
                bus, run_id, tool_call,
                "permission_denied",
                "Permission denied by user. You may not execute this command. "
                "Try an alternative approach or ask the user what to do.",
                elapsed(),
            )

    from myclaude.core.session.checkpoints import current_turn
    from uuid import uuid4
    turn = current_turn.get() if tool.name in {"edit_file", "write_file"} else None

    async def hook(phase):
        command = getattr(turn.settings, phase)
        if command:
            call = ToolCallBlock(phase + "-" + uuid4().hex, "bash", {"command":command})
            check = await invoke_tool(registry, call, bus, run_id,
                                      permission_manager=permission_manager, session_id=session_id)
            if check.is_error:
                turn.hook_failed = True
                state = "Write blocked" if phase == "before_write" else "File already written"
                return await _fail(bus, run_id, tool_call, "hook_failed",
                                   f"{phase} failed. {state}. {check.content[:1000]}", elapsed())

    if turn:
        failure = await hook("before_write")
        if failure:
            return failure

    # 只有工具调用本身参与重试。客户端收到最终事件后会关闭工具卡片。
    attempt = 1
    while True:
        # The owner may have left during approval, event delivery or retry backoff.
        if registry.stop_requested.is_set():
            return await _fail(bus, run_id, tool_call, "cancelled", "Client disconnected",
                               elapsed(), attempt=attempt)
        try:
            result = await asyncio.wait_for(
                action.execute() if action else tool.invoke(dict(tool_call.input)), timeout=timeout
            )
        except RateLimitedError as exc:
            result = ToolResult(str(exc), is_error=True, error_type="rate_limited")
        except BlockingIOError as exc:
            result = ToolResult(str(exc), is_error=True, error_type="transient_error")
        except TimeoutError:
            result = ToolResult(
                f"tool timed out after {timeout}s", is_error=True, error_type="timeout"
            )
        except PermissionError:
            result = ToolResult("Access denied", is_error=True, error_type="permission_denied")
        except Exception as exc:
            result = ToolResult(str(exc), is_error=True, error_type="runtime_error")

        if not result.is_error:
            break

        error_type = result.error_type or "runtime_error"
        if error_type not in _RETRYABLE or attempt > tool.max_retries:
            return await _fail(
                bus, run_id, tool_call, error_type, result.content, elapsed(),
                attempt=attempt,
            )

        await asyncio.sleep(_RETRY_BASE_S * 2 ** (attempt - 1))
        attempt += 1

    if turn:
        failure = await hook("after_write")
        if failure:
            return failure

    await _publish_outcome(
        bus,
        ToolCallFinishedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            elapsed_ms=elapsed(),
            output=result.content,
            ts=_now(),
        ),
    )
    return result
