from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from myclaude.core.bus.envelope import HandlerError
from myclaude.core.session.commands import CONTROL_COMMANDS
from myclaude.core.bus.events import (
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionMessageReceivedEvent,
    SessionResumedEvent,
    SessionWaitingForInputEvent,
    SkillInvokedEvent,
)
from myclaude.core.events.bus import EventBus
from myclaude.core.config import get_workspace_config
from myclaude.core.runs import new_run_id
from myclaude.core.session.model import Session, SessionMode
from myclaude.core.session.store import SessionStore
from myclaude.core.skills.loader import SkillLoader
from myclaude.core.workspace import Workspace
from myclaude.core.tools.registry import READ_ONLY

if TYPE_CHECKING:
    from myclaude.core.llm.base import LLMProvider
    from myclaude.core.runner import AgentRunner

SESSION_NOT_FOUND = -32010
SESSION_CLOSED = -32011
SESSION_BUSY = -32012
COMPACT_PROVIDER_MISSING = -32020
COMPACT_FAILED = -32021

def _now()->str:
    return datetime.now(UTC).isoformat()

class SessionManager:
    # 初始化会话管理器，接入文件存储、runner 工厂、事件总线和可选的 LLM provider
    def __init__(
        self,
        store: SessionStore,
        runner_factory: Callable[[], AgentRunner],
        bus: EventBus,
        *,
        provider: LLMProvider | None = None,
        provider_factory: Callable[[Session], LLMProvider] | None = None,
    ) -> None:
        self._store = store
        self._runner_factory = runner_factory
        self._bus = bus
        self._provider = provider
        self._provider_factory = provider_factory
        self._sessions: dict[str, Session] = {}
        self._turns: dict[str, asyncio.Task] = {}
        self._active_runs: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}

#创建session 然后写入josn
    async def create(
        self, mode: SessionMode, title: str = "", *, workspace: Workspace | None = None
    ) -> Session:
        sid = f"sess-{uuid.uuid4().hex[:12]}"
        ts = _now()
        session = Session(
            id=sid,
            mode=mode,
            status="active",
            title=title,
            created_at=ts,
            updated_at=ts,
            run_ids=[],
            workspace=workspace or Workspace(),
            config=get_workspace_config(workspace) if workspace is not None else None,
        )

        self._locks[sid] = asyncio.Lock()
        self._store.write_meta(session)
        self._sessions[sid] = session
        await self._bus.publish(
            SessionCreatedEvent(session_id=sid, mode=mode, ts=ts)
        )
        return session
    #启动agent run 然后呢追加thread
    async def seed_message(self,sid:str,content:str,*,run_id:str|None=None)->str:
        session=self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")

        async with lock:
            if session.status == "closed" or session.stop_requested.is_set():
                raise HandlerError(SESSION_CLOSED, "session already closed")

            if session.status == "waiting_for_input":
                await self._bus.publish(
                    SessionResumedEvent(session_id=sid, ts=_now())
                )

            run_id = run_id or new_run_id()

            # Skill 解析：/review 这类输入仍然是 thread 里的原始用户消息，
            # 但把渲染后的 skill prompt 作为 system_prompt_override 传给 runner。
            goal = content
            system_prompt_override: str | None = None
            tool_whitelist: list[str] | None = None
            command = content.split(maxsplit=1)[0].casefold() if content.strip() else ""
            if command in CONTROL_COMMANDS:
                raise HandlerError(-32602, "Use session.control for local commands")
            if command in {"/plan", "/review"} and session.journal.active:
                raise HandlerError(SESSION_BUSY, "Background tasks still running")
            if command == "/plan":
                session.plan = ""
            planning = session.plan is not None and command != "/approve"
            if command == "/approve":
                if not session.plan or content.strip() != "/approve":
                    raise HandlerError(-32602, "No plan to approve")
                system_prompt_override = "Execute this approved plan within existing permissions:\n" + session.plan
                session.plan = None
            elif planning:
                session.plan = ""
                system_prompt_override = (
                    "Read-only planning. Produce a complete updated plan with acceptance tests. "
                    "Do not execute. Ask the user to use /approve or /cancel-plan."
                )
                tool_whitelist = sorted(READ_ONLY)
            elif content.startswith("/") and len(content) > 1:
                parts = content[1:].split(None, 1)
                skill_name = parts[0] if parts else ""
                arguments = parts[1] if len(parts) > 1 else ""
                loader = SkillLoader(session.workspace)
                skill = loader.resolve(skill_name)
                if skill is not None:
                    system_prompt_override = loader.render_prompt(
                        skill, arguments
                    )
                    tool_whitelist = skill.allowed_tools or None
                    await self._bus.publish(
                        SkillInvokedEvent(
                            session_id=sid,
                            skill_name=skill_name,
                            arguments=arguments,
                            run_id=run_id,
                            ts=_now(),
                        )
                    )

            if command == "/review":
                tool_whitelist = sorted(READ_ONLY.intersection(tool_whitelist or READ_ONLY))
                if not system_prompt_override:
                    system_prompt_override = "Inspect the requested code in read-only mode."

            #先写进thread 再启动runner
            self._store.append_message(sid, "user", content)
            await self._bus.publish(
                SessionMessageReceivedEvent(
                    session_id=sid, content=content, ts=_now()
                )
            )

            if not session.title:
                session.title = content[:40]

            session.run_ids.append(run_id)
            session.updated_at = _now()
            self._store.write_meta(session)

            runner = self._runner_factory()
            self._active_runs[sid] = run_id
            try:
                turn = asyncio.create_task(runner.run_and_capture(
                    goal,
                    run_id=run_id,
                    session=session,
                    store=self._store,
                    system_prompt_override=system_prompt_override,
                    tool_whitelist=tool_whitelist,
                ))
                self._turns[sid] = turn
                try:
                    outcome = await turn
                    if planning and outcome and outcome.status == "success":
                        session.plan = outcome.result.strip()
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
            finally:
                self._turns.pop(sid, None)
                self._active_runs.pop(sid, None)

            if session.mode == "one_shot" or session.stop_requested.is_set():
                await self._finish_close(session)
            else:
                session.updated_at = _now()
                session.status = "waiting_for_input"
                self._store.write_meta(session)
                await self._bus.publish(
                    SessionWaitingForInputEvent(
                        session_id=sid,
                        last_run_id=run_id,
                        ts=session.updated_at,
                    )
                )
            return run_id

    async def control(self, sid: str, content: str) -> str:
        session = self._get_session(sid)
        if not self.is_live(sid):
            raise HandlerError(SESSION_CLOSED, "Session closed")
        if self._locks[sid].locked():
            raise HandlerError(SESSION_BUSY, "Session busy")
        if session.journal.active and content.split()[:1] in (["/undo"], ["/restore"], ["/checkpoint"]):
            raise HandlerError(SESSION_BUSY, "Background tasks still running")
        if content == "/cancel-plan":
            session.plan = None
            return "Plan cancelled"
        if session.plan is not None and content.split()[:1] not in (["/diff"], ["/checkpoints"]):
            raise HandlerError(-32602, "Read-only plan active")
        try:
            if not content.strip():
                raise ValueError("Missing command")
            if content.split()[0] in {"/memory", "/remember", "/forget"}:
                from myclaude.core.memory.project import memory
                return memory(session.workspace, content) or "No project memory"
            return await session.journal.control(session.workspace, content)
        except (ValueError, OSError, RuntimeError) as exc:
            raise HandlerError(-32602, str(exc)) from exc

    def cancel_run(self, sid: str, expected: str | None = None) -> str | None:
        current = self._active_runs.get(sid)
        if expected is not None and current != expected:
            raise HandlerError(SESSION_NOT_FOUND, "Run no longer active")
        task = self._turns.get(sid)
        if not task or task.done() or task.cancelling():
            return None
        task.cancel()
        return current

    async def close(self, sid: str) -> None:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        async with lock:
            await self._finish_close(session)

    async def _finish_close(self, session: Session) -> None:
        if session.status == "closed":
            return
        session.stop_requested.set()
        session.status = "closed"
        session.plan = None
        session.journal.points.clear()
        session.journal.confirmation = None
        session.updated_at = _now()
        self._store.write_meta(session)
        await self._bus.publish(
            SessionClosedEvent(session_id=session.id, ts=session.updated_at)
        )

    def request_stop(self, sid: str) -> None:
        session = self._sessions.get(sid)
        if session is not None:
            session.stop_requested.set()

    async def release(self, sid: str) -> None:
        """Wait for an in-flight turn to persist its results before dropping ownership."""
        session = self._sessions.get(sid)
        if session is None:
            return
        session.stop_requested.set()
        async with self._locks[sid]:
            try:
                await self._finish_close(session)
            finally:
                self._sessions.pop(sid, None)
                self._locks.pop(sid, None)

    # 手动压缩只更新摘要，保留完整的 thread.jsonl。
    async def compact(self, sid: str, focus: str = "") -> Any:
        session = self._get_session(sid)
        if session.status == "closed" or session.stop_requested.is_set():
            raise HandlerError(SESSION_CLOSED, "session already closed")
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")

        provider = self._provider
        if provider is None and self._provider_factory is not None:
            try:
                provider = self._provider_factory(session)
            except (Exception, SystemExit) as exc:
                raise HandlerError(
                    COMPACT_PROVIDER_MISSING,
                    f"provider not available for compaction: {exc}",
                ) from exc
        if provider is None:
            raise HandlerError(
                COMPACT_PROVIDER_MISSING,
                "provider not available for compaction",
            )

        async with lock:
            from myclaude.core.bus.commands import SessionCompactResult
            from myclaude.core.compact.compactor import Compactor

            messages = self._store.read_context(sid, compaction=session.config.compaction if session.config else None)
            compactor = Compactor(
                self._bus,
                self._store.session_dir(sid),
                sid,
            )
            result = await compactor.compact_messages(
                messages,
                provider,
                focus=focus,
            )
            # Even an unusable summary can consume billable tokens.
            self._store.write_meta(session)
            if result is None:
                raise HandlerError(
                    COMPACT_FAILED,
                    "compaction failed or not beneficial",
                )
            # 手动压缩同样留一份摘要，方便事后审计
            compactor.write_summary(result.summary_text)
            self._store.save_summary(sid, result.summary_text)
            return SessionCompactResult(
                summary_tokens=result.summary_tokens,
                saved_tokens=max(
                    0,
                    result.original_token_estimate - result.summary_tokens,
                ),
            )

    #读取历史
    async def get_history(self, sid: str) -> list[dict[str, Any]]:
        config = self._get_session(sid).config
        return self._store.read_messages(sid, compaction=config.compaction if config else None)

    def usage(self, sid: str) -> dict:
        session = self._get_session(sid)
        return {"usage": session.usage.snapshot(), "turn": session.last_turn.snapshot()}

    def owns_run(self, sid: str, run_id: str) -> bool:
        session = self._sessions.get(sid)
        return session is not None and run_id in session.run_ids

    def is_live(self, sid: str, run_id: str | None = None) -> bool:
        session = self._sessions.get(sid)
        if session is None or session.status == "closed" or session.stop_requested.is_set():
            return False
        if run_id is not None:
            return self._active_runs.get(sid) == run_id
        return True

    #去session 不存在的话抛出结构化异常
    def _get_session(self, sid: str) -> Session:
        session = self._sessions.get(sid)
        if session is None:
            raise HandlerError(SESSION_NOT_FOUND, "session not found")
        return session
