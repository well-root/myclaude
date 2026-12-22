from __future__ import annotations
import asyncio
import datetime
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

from myclaude.core.events.bus import PermissionDeliveryError
from myclaude.core.permissions.policy import (
    DEFAULT_POLICIES,
    UNKNOWN_TOOL_POLICY,
    PermissionDecision,
    ToolPolicy,
    evaluate as evaluate_policy,
    param_preview,
)
from myclaude.core.permissions.storage import load_policy_file, project_policy_path, save_policy_file
from myclaude.core.workspace import Workspace


logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.datetime.now(UTC).isoformat()


@dataclass
class _PendingRequest:
    future: asyncio.Future[str]
    session_id: str
    tool_name: str


class PermissionManager:
    """Share pending requests across Core, but scope every grant to its workspace."""

    def __init__(
        self,
        policies: dict[str, ToolPolicy] | None = None,
        *,
        policy_file: Path | None = None,
        timeout_s: float = 60.0,
    ) -> None:
        self.policies = dict(DEFAULT_POLICIES) if policies is None else policies
        self.pending: dict[str, _PendingRequest] = {}
        self.policy_file = policy_file.expanduser().absolute() if policy_file is not None else None
        self._default_workspace = Workspace()
        legacy = load_policy_file(self.policy_file) if self.policy_file is not None else {}
        self._legacy_denied = {name for name, value in legacy.items() if value == "deny"}
        self._projects: dict[Workspace, dict[str, str]] = {}
        self._versions = {}
        self.timeout_s = timeout_s

    def _version(self, path: Path):
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _decisions(self, workspace: Workspace) -> dict[str, str]:
        if self.policy_file is None:
            return self._projects.setdefault(workspace, {})
        path = project_policy_path(self.policy_file, workspace)
        version = self._version(path)
        if workspace not in self._projects or version != self._versions.get(workspace):
            self._projects[workspace] = load_policy_file(path, workspace=workspace)
            self._versions[workspace] = version
        return self._projects[workspace]

    def list_policy(self, workspace: Workspace) -> dict[str, str]:
        return {**self._decisions(workspace), **dict.fromkeys(self._legacy_denied, "deny (global)")}

    def update_policy(self, workspace: Workspace, name: str, action: str) -> None:
        if not name.strip() or action not in {"allow", "deny", "revoke"}:
            raise ValueError("Expected a tool name and allow, deny or revoke")
        if name in self._legacy_denied:
            raise ValueError("Global denial cannot be changed per project")
        data = self._decisions(workspace).copy()
        if action == "revoke":
            data.pop(name, None)
        else:
            data[name] = action
        if self.policy_file is not None:
            path = project_policy_path(self.policy_file, workspace)
            save_policy_file(data, path, workspace=workspace)
        self._projects[workspace] = data

    def evaluate(
        self, tool_name: str, params: dict[str, Any], session_id: str = "",
        *, workspace: Workspace | None = None,
    ) -> PermissionDecision:
        """Preview the same project rules used during execution, without prompting."""
        workspace = workspace or self._default_workspace
        if tool_name in self._legacy_denied:
            return PermissionDecision.DENY
        try:
            saved = self._decisions(workspace).get(tool_name)
        except (OSError, ValueError):
            logger.error("Cannot read project policy, blocking tool execution")
            return PermissionDecision.DENY
        return evaluate_policy(
            tool_name,
            params,
            self.policies.get(tool_name, UNKNOWN_TOOL_POLICY),
            persistent_decision=saved,
            workspace=workspace,
        )

    async def check_and_wait(
        self,
        tool_use_id: str,
        tool_name: str,
        params: dict[str, Any],
        session_id: str,
        event_emitter: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        workspace: Workspace | None = None,
    ) -> tuple[bool, str]:
        workspace = workspace or self._default_workspace
        decision = self.evaluate(tool_name, params, session_id=session_id, workspace=workspace)
        if decision == PermissionDecision.DENY:
            return False, "auto_deny"
        if decision == PermissionDecision.ALLOW:
            return True, "auto_allow"

        if tool_use_id in self.pending:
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

        # A second session can deny the same tool while this prompt is open.
        if self.evaluate(tool_name, params, session_id, workspace=workspace) == PermissionDecision.DENY:
            return False, "auto_deny"
        if tool_name == "git_commit" and raw == "always_allow":
            raw = "allow_once"
        if raw in ("always_allow", "always_deny"):
            value = "allow" if raw == "always_allow" else "deny"
            if not self._remember(workspace, tool_name, value):
                return value == "allow", f"{value}_once"
        return raw in ("allow_once", "always_allow"), raw

    def _remember(self, workspace: Workspace, tool_name: str, value: str) -> bool:
        saved = self._decisions(workspace)
        if self.policy_file is not None:
            path = project_policy_path(self.policy_file, workspace)
            try:
                save_policy_file({**saved, tool_name: value}, path, workspace=workspace)
            except (OSError, ValueError):
                logger.error("Cannot save project policy, no persistent grant issued")
                # Keep a denial in memory, but never cache an unsaved grant.
                if value == "deny":
                    saved[tool_name] = value
                return False
        saved[tool_name] = value
        return True

    def respond(self, tool_use_id: str, decision: str) -> None:
        # Keep the ID reserved until its waiter exits the finally block.
        req = self.pending.get(tool_use_id)
        if req is None:
            logger.warning("permission.respond: unknown tool_use_id=%s", tool_use_id)
            return
        if not req.future.done():
            req.future.set_result(decision)

    #客户端拒绝所有的请求 防止挂起
    def cancel_session(self, session_id: str, reason: str = "client_disconnected") -> None:
        to_cancel = [
            uid for uid, req in self.pending.items()
            if req.session_id == session_id
        ]
        for uid in to_cancel:
            req = self.pending[uid]
            if not req.future.done():
                logger.debug(
                    "permission: cancel pending tool_use_id=%s reason=%s", uid, reason
                )
                req.future.set_result("deny_once")
