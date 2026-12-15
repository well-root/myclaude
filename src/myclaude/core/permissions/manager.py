from __future__ import annotations
import asyncio
import datetime
import logging
import re
from collections.abc import Awaitable,Callable
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

from myclaude.core.events.bus import PermissionDeliveryError
from myclaude.core.permissions.policy import (
    DEFAULT_POLICIES,
    PermissionDecision,
    ToolPolicy,
    matches_outside_cwd,
    param_preview,
)
from myclaude.core.permissions.storage import load_policy_file, save_policy_file


logger = logging.getLogger(__name__)

def _now()->str:
    return datetime.datetime.now(UTC).isoformat()

@dataclass
class _PendingRequest:
    future: asyncio.Future[str]
    session_id: str
    tool_name: str

#管理员的使用权限 评估超时之类的操作
class PermissionManager:
    def __init__(
            self,
            policies: dict[str, ToolPolicy]|None=None,
            *,
            policy_file:Path|None=None,
            timeout_s:float=60.0,

    ) -> None:
        self.policies:dict[str, ToolPolicy] = policies or dict(DEFAULT_POLICIES)
        self.pending:dict[str,_PendingRequest]={}
        self.policy_file:Path=policy_file
        self._persistent_always: dict[str, str] = (
            load_policy_file(policy_file) if policy_file is not None else {}
        )
        self._session_always: dict[tuple[str, str], str] = {}
        self.timeout_s:float=timeout_s

        # 对工具名 + 参数执行 4 层静态评估，不挂起
    def evaluate(self, tool_name: str, params: dict[str, Any]) -> PermissionDecision:
        from myclaude.core.permissions.policy import evaluate
        policy = self.policies.get(tool_name)
        return evaluate(tool_name, params, policy)

    #进行权限的检查
    async def check_and_wait(
            self,
            tool_use_id: str,
            tool_name: str,
            params: dict[str, Any],
            session_id: str,
            event_emitter: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> tuple[bool, str]:
        command = str(params.get("command", "")) if tool_name == "bash" else ""
        policy = self.policies.get(tool_name)

        if command and policy:
            for pat in policy.deny_patterns:
                if re.search(pat, command):
                    logger.debug("permission: deny_pattern hit tool=%s", tool_name)
                    return False, "auto_deny"


        outside_cwd=bool(command and matches_outside_cwd(command))

        if not outside_cwd:
            #sessiom缓存
            session_key=(session_id, tool_name)
            if session_key in self._session_always:
                cached = self._session_always[session_key]
                logger.debug("permission: session cache hit tool=%s decision=%s", tool_name, cached)
                return cached == "allow", f"auto_{cached}"


        #session总是统一的 跨越session
        if tool_name in self._persistent_always:
            cached = self._persistent_always[tool_name]
            logger.debug("permission: persistent cache hit tool=%s decision=%s", tool_name, cached)
            return cached == "allow", f"auto_{cached}"

        if command and policy:
            for pat in policy.allow_patterns:
                if re.search(pat, command):
                    return True, "auto_allow"

        if policy is not None:
            if policy.default == PermissionDecision.ALLOW:
                return True, "auto_allow"
            if policy.default == PermissionDecision.DENY:
                return False, "auto_deny"


        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        self.pending[tool_use_id] = _PendingRequest(
            future=future,
            session_id=session_id,
            tool_name=tool_name,
        )

        try:
            await event_emitter(
                {
                    "type": "permission.requested",
                    "tool_use_id": tool_use_id,
                    "tool_name": tool_name,
                    "params": params,
                    "param_preview": param_preview(tool_name, params),
                    "session_id": session_id,
                    "ts": _now(),
                }
            )
            if self.timeout_s > 0:
                raw = await asyncio.wait_for(future, timeout=self.timeout_s)
            else:
                raw = await future
        except PermissionDeliveryError:
            return False, "undeliverable"
        except asyncio.TimeoutError:
            logger.info("permission: timeout tool_use_id=%s tool=%s", tool_use_id, tool_name)
            return False, "timeout"
        finally:
            self.pending.pop(tool_use_id, None)

        allowed = self._apply_response(raw, session_id, tool_name)
        return allowed, raw


    #返回客户端的决策
    def respond(self,tool_use_id:str,decision:str)->None:
        req=self.pending.pop(tool_use_id, None)
        if req is None:
            logger.warning("permission.respond: unknown tool_use_id=%s", tool_use_id)
            return
        if not req.future.done():
            req.future.set_result(decision)



    #更新session 和进行persistent缓存 返回是否放行的结构
    def _apply_response(self, decision: str, session_id: str, tool_name: str) -> bool:
        allow = decision in ("allow_once", "always_allow")
        if decision == "always_allow":
            self._session_always[(session_id, tool_name)] = "allow"
            self._persistent_always[tool_name] = "allow"
            logger.info(
                "permission: always allow tool=%s policy_file=%s persistent=%s",
                tool_name, self.policy_file, self._persistent_always,
            )
            if self.policy_file is not None:
                try:
                    save_policy_file(self._persistent_always, self.policy_file)
                    logger.info("permission: policy.toml written path=%s", self.policy_file)
                except Exception:
                    logger.exception("permission: failed to write policy.toml path=%s", self.policy_file)
            else:
                logger.warning("permission: policy_file is None, skipping persistence")
        elif decision == "always_deny":
            self._session_always[(session_id, tool_name)] = "deny"
            self._persistent_always[tool_name] = "deny"
            logger.info(
                "permission: always deny tool=%s policy_file=%s persistent=%s",
                tool_name, self.policy_file, self._persistent_always,
            )
            if self.policy_file is not None:
                try:
                    save_policy_file(self._persistent_always, self.policy_file)
                    logger.info("permission: policy.toml written path=%s", self.policy_file)
                except Exception:
                    logger.exception("permission: failed to write policy.toml path=%s", self.policy_file)
            else:
                logger.warning("permission: policy_file is None, skipping persistence")
        return allow


    #客户端拒绝所有的请求 防止挂起
    def cancel_session(self, session_id: str, reason: str = "client_disconnected") -> None:
        to_cancel = [
            uid for uid, req in self.pending.items()
            if req.session_id == session_id
        ]
        for uid in to_cancel:
            req = self.pending.pop(uid)
            if not req.future.done():
                logger.debug(
                    "permission: cancel pending tool_use_id=%s reason=%s", uid, reason
                )
                req.future.set_result("deny_once")




