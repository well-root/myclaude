#daemon 的监听TCP
from __future__ import annotations
import time
import asyncio
import datetime
import logging
import signal
from collections.abc import Awaitable
from typing import Any
import sys
from pathlib import Path
from pydantic import BaseModel


import myclaude
from myclaude.core.bus.commands import (
    AgentRunCommand,
    AgentRunResult,
    EventSubscriberResult,
    EventSubscriberCommand,
    PongResult,
    SessionCloseCommand,
    SessionCloseResult,
    SessionCreateCommand,
    SessionCreateResult,
    SessionGetHistoryCommand,
    SessionGetHistoryResult,
    SessionSendMessageCommand,
    SessionSendMessageResult,
    SessionCompactCommand,
    SessionCompactResult,
    PermissionRespondResult, PermissionRespondCommand,
)
from myclaude.core.bus.envelope import EventPushEnvelope, HandlerError, INVALID_PARAMS
from myclaude.core.bus.events import SessionClosedEvent
from myclaude.core.config import get_config, myclaudeconfig
from myclaude.core.events.bus import EventBus
from myclaude.core.logging_setup import setup_logging
from myclaude.core.llm.provider import AnthropicProvider
from myclaude.core.mcp.server import McpServerManager
from myclaude.core.runner import AgentRunner
from myclaude.core.resources import Scheduler
from myclaude.core.subagent.registry import BackgroundTaskRegistry

from myclaude.core.runs import new_run_id, read_run_events
from myclaude.core.session import Session, SessionManager, SessionMode, SessionStore
from myclaude.core.workspace import WorkspaceRoots
from myclaude.core.trace.record import TraceRecord
from myclaude.core.trace.writer import TraceWriter
from myclaude.core.transport.ipc_broadcaster import IpcEventBroadcaster
from myclaude.core.transport.socket_server import (
    SocketServer,
    get_connection_writer,
    get_connection_sessions,
)

from myclaude.core.permissions.manager import PermissionManager

logger=logging.getLogger(__name__)

def _now()->str:
    return datetime.datetime.now(datetime.UTC).isoformat()

class coreAPP:
    def __init__(self) -> None:
        self.start_time=time.monotonic()
        self.bus = EventBus()
        self.broadcaster:IpcEventBroadcaster|None=None
        self.trace:TraceWriter |None=None
        #成为订阅者
        self.running_runs:set[asyncio.Task[None]]=set()
        self.config:myclaudeconfig|None=None
        self.sessions:SessionManager|None=None
        self.permission_manager:PermissionManager|None=None
        self.mcp_manager:McpServerManager|None=None
        self.task_registry:BackgroundTaskRegistry=BackgroundTaskRegistry()
        self.workspace_roots = WorkspaceRoots()
        self.bus.subscribe(self._on_session_closed)

    async def _on_session_closed(self, event: BaseModel) -> None:
        if isinstance(event, SessionClosedEvent):
            await self._cancel_session_work(event.session_id)

    async def _cancel_session_work(self, sid: str) -> None:
        if self.permission_manager is not None:
            self.permission_manager.cancel_session(sid)
        await self.task_registry.cancel_session(sid)

    def disconnect_session(self, sid: str) -> Awaitable[None]:
        # Signal every session on the socket before awaiting any one of its runs.
        assert self.sessions is not None
        self.sessions.request_stop(sid)
        return self._release_session(sid)

    async def _release_session(self, sid: str) -> None:
        assert self.sessions is not None
        try:
            await self._cancel_session_work(sid)
        finally:
            await self.sessions.release(sid)


    #处理core.ping返回版本
    async def ping_handler(self,params:dict[str, Any]) -> PongResult:
        client=params.get("client","unknown")
        logger.debug("ping received")
        return PongResult(
            server_version=myclaude.__version__,
            uptime_ms=int(
                (time.monotonic() - self.start_time) * 1000
            ),
            received_at=datetime.datetime.now(
                datetime.UTC
            ).isoformat(),
        )

    #处理core.ping请求 然后返回服务的版本 运行市场和接收时间
    async def _handle_line(self,params:dict[str,Any])->PongResult:
        return await self.ping_handler(params)

    async def _trace_event_handler(self, event: BaseModel) -> None:
        if self.trace is None:
            return
        data = event.model_dump()
        self.trace.emit(
            TraceRecord(
                ts=_now(),
                direction="CORE",
                layer="event",
                kind="event",
                run_id=data.get("run_id"),
                data=data,
            )
        )



    async def _create_session(
        self, mode: SessionMode, title: str, workspace_root: str | None
    ) -> Session:
        assert self.sessions is not None
        try:
            workspace = self.workspace_roots.select(workspace_root)
            session = await self.sessions.create(mode, title, workspace=workspace)
        except (ValueError, OSError, RuntimeError) as exc:
            raise HandlerError(INVALID_PARAMS, f"Invalid workspace: {exc}") from exc
        if get_connection_writer().is_closing():
            await self.disconnect_session(session.id)
            raise HandlerError(INVALID_PARAMS, "Connection closed")
        get_connection_sessions().add(session.id)
        return session

    @staticmethod
    def _require_session(session_id: str) -> None:
        if session_id not in get_connection_sessions():
            raise HandlerError(INVALID_PARAMS, "Unknown session on this connection")

    async def agent_run_handler(self,params:dict[str,Any])->AgentRunResult:
        assert self.config is not None
        assert self.sessions is not None

        cmd=AgentRunCommand.model_validate(params)
        session = await self._create_session("one_shot", cmd.goal[:40], cmd.workspace_root)
        run_id = new_run_id()
        # Register before scheduling so even an immediate run.started is scoped.
        sub_id = None
        if cmd.event_topics:
            assert self.broadcaster is not None
            writer = get_connection_writer()
            if not writer.is_closing():
                sub_id = self.broadcaster.subscribe(
                    writer, cmd.event_topics, f"run:{run_id}", owner_session=session.id
                )

        async def execute() -> None:
            try:
                if not self.sessions.is_live(session.id):
                    return
                await self.sessions.seed_message(session.id, cmd.goal, run_id=run_id)
            finally:
                if sub_id is not None and self.broadcaster is not None:
                    self.broadcaster.unsubscribe_id(sub_id)

        task = asyncio.create_task(execute())

        self.running_runs.add(task)
        task.add_done_callback(self.on_run_done)
        return AgentRunResult(run_id=run_id, workspace_root=str(session.workspace.root))

        # 创建 chat / one_shot session

    async def session_create_handler(
            self, params: dict[str, Any]
    ) -> SessionCreateResult:
        assert self.sessions is not None
        cmd = SessionCreateCommand.model_validate(params)
        session = await self._create_session(cmd.mode, cmd.title, cmd.workspace_root)
        return SessionCreateResult(
            session_id=session.id, status=session.status, workspace_root=str(session.workspace.root)
        )

    # 向 session 发送消息，等这一轮 run 完成才返回
    async def session_send_handler(
            self, params: dict[str, Any]
    ) -> SessionSendMessageResult:
        assert self.sessions is not None
        cmd = SessionSendMessageCommand.model_validate(params)
        self._require_session(cmd.session_id)
        run_id = await self.sessions.seed_message(cmd.session_id, cmd.content)
        return SessionSendMessageResult(run_id=run_id)

    # 返回当前连接所拥有的会话用量。
    async def control_handler(self, params: dict[str, Any]) -> dict:
        assert self.sessions is not None
        cmd = SessionSendMessageCommand.model_validate(params)
        self._require_session(cmd.session_id)
        return {"text": await self.sessions.control(cmd.session_id, cmd.content)}

    async def usage_handler(self, params: dict[str, Any]) -> dict:
        assert self.sessions is not None and self.config is not None
        sid = SessionGetHistoryCommand.model_validate(params).session_id
        self._require_session(sid)
        return {**self.sessions.usage(sid), "budget": self.config.budget.model_dump()}

    async def cancel_handler(self, params: dict[str, Any]) -> dict:
        assert self.sessions is not None
        sid = SessionGetHistoryCommand.model_validate(params).session_id
        self._require_session(sid)
        rid = self.sessions.cancel_run(sid, params.get("run_id"))
        if rid:
            await self.task_registry.cancel_run(sid, rid)
        return {"cancelled": rid is not None, "run_id": rid}

    async def session_history_handler(
            self, params: dict[str, Any]
    ) -> SessionGetHistoryResult:
        assert self.sessions is not None
        cmd = SessionGetHistoryCommand.model_validate(params)
        self._require_session(cmd.session_id)
        messages = await self.sessions.get_history(cmd.session_id)
        return SessionGetHistoryResult(messages=messages)

    # 关闭 session
    async def session_close_handler(
            self, params: dict[str, Any]
    ) -> SessionCloseResult:
        assert self.sessions is not None
        cmd = SessionCloseCommand.model_validate(params)
        self._require_session(cmd.session_id)
        await self.sessions.close(cmd.session_id)
        return SessionCloseResult(status="closed")

    #记录异常
    def on_run_done(self,task:asyncio.Task[None])->None:
        self.running_runs.discard(task)
        if task.cancelled():
            logger.info("run task cancelled")
            return
        exc=task.exception()
        if exc is not None:
            logger.error("run task failed: %s", exc,exc_info=exc)

    def _subscription_session(self, cmd: EventSubscriberCommand) -> str | None:
        """Validate live scope and replay together, before sending any data."""
        assert self.sessions is not None and self.config is not None
        if cmd.scope == "global" and self.config.allow_global_events:
            return None

        owned = get_connection_sessions()
        kind, _, value = cmd.scope.partition(":")
        replay = cmd.replay_from_run
        if kind == "session" and value in owned:
            if replay is None or self.sessions.owns_run(value, replay):
                return value
        if kind == "run" and (replay is None or replay == value):
            for sid in owned:
                if self.sessions.owns_run(sid, value):
                    return sid
        raise HandlerError(INVALID_PARAMS, "Event scope or replay not available on this connection")

    async def subscribe_handler(self, params: dict[str, Any]) -> EventSubscriberResult:
        assert self.broadcaster is not None and self.sessions is not None
        cmd = EventSubscriberCommand.model_validate(params)
        writer = get_connection_writer()
        session_id = self._subscription_session(cmd)
        replayed = 0
        if cmd.replay_from_run is not None:
            replayed = await self.replay_events(
                cmd.replay_from_run, writer, cmd.topic, session_id=session_id
            )
        if writer.is_closing():
            raise HandlerError(INVALID_PARAMS, "Connection closed")
        run_id = cmd.scope[4:] if cmd.scope.startswith("run:") else None
        if session_id is not None and not self.sessions.is_live(session_id, run_id):
            return EventSubscriberResult(subscriber_id=None, replayed_count=replayed)
        sub_id = self.broadcaster.subscribe(
            writer, cmd.topic, cmd.scope, owner_session=session_id
        )
        return EventSubscriberResult(subscriber_id=sub_id, replayed_count=replayed)

    async def replay_events(
        self, run_id: str, writer: asyncio.StreamWriter, topics: list[str],
        *, session_id: str | None = None,
    ) -> int:
        count = 0
        for event in read_run_events(run_id, session_id=session_id):
            if not IpcEventBroadcaster.matches_topic(event["type"], topics):
                continue
            envelope = EventPushEnvelope(event=event)
            writer.write(envelope.model_dump_json().encode() + b"\n")
            count += 1
        if count:
            await writer.drain()
        return count

    # 接收客户端权限审批响应，resolve 对应挂起的 Future
    async def permission_respond_handler(
            self, params: dict[str, Any]
    ) -> PermissionRespondResult:
        cmd = PermissionRespondCommand.model_validate(params)
        logger.info(
            "permission.respond received tool_use_id=%s decision=%s",
            cmd.tool_use_id, cmd.decision,
        )
        assert self.permission_manager is not None
        request = self.permission_manager.pending.get(cmd.tool_use_id)
        if (request is None or request.future.done()
                or request.session_id not in get_connection_sessions()
                or (self.sessions is not None and not self.sessions.is_live(request.session_id))):
            raise HandlerError(INVALID_PARAMS, "No pending approval on this connection")
        self.permission_manager.respond(cmd.tool_use_id, cmd.decision)
        return PermissionRespondResult()

    # 手动压缩保存独立的摘要，保留原始对话。
    async def session_compact_handler(
            self, params: dict[str, Any]
    ) -> SessionCompactResult:
        assert self.sessions is not None
        cmd = SessionCompactCommand.model_validate(params)
        self._require_session(cmd.session_id)
        result = await self.sessions.compact(cmd.session_id, cmd.focus)
        return result  # type: ignore[no-any-return]

    async def run(self)->None:
        self.start_time=time.monotonic()
        self.config = get_config()
        setup_logging(self.config)

        if self.config.trace.enabled:
            trace_path = Path(self.config.trace.trace_file).expanduser()
            self.trace = TraceWriter(trace_path, include_payload=self.config.trace.include_llm_payload,
                                     max_bytes=self.config.trace.max_bytes, backups=self.config.trace.backups)
            await self.trace.start()
            self.bus.subscribe(self._trace_event_handler)
        self.broadcaster=IpcEventBroadcaster(trace=self.trace)
        self.bus.subscribe(self.broadcaster.handle)

        # 共享审批队列，按工作空间加载永久决策。
        policy_file = Path("~/.myclaude/policy.toml").expanduser()
        self.permission_manager = PermissionManager(
            policy_file=policy_file,
            timeout_s=self.config.permission.timeout_s,
        )
        logger.info(
            "permission manager: timeout_s=%.1f, project-scoped decisions",
            self.config.permission.timeout_s,
        )


        # MCP：daemon 启动时连接所有配置的 server，失败只记录日志不阻塞启动
        self.mcp_manager = McpServerManager()
        if self.config.mcp.servers:
            logger.info("mcp: starting %d server(s)", len(self.config.mcp.servers))
            await self.mcp_manager.start_all(self.config.mcp.servers)

        #集中会话数据 放到用户目录；tool_result 截断阈值来自 [compaction]
        store = SessionStore(
            Path("~/.myclaude/sessions").expanduser(),
            tool_result_limit=self.config.compaction.tool_result_limit,
            tool_result_keep=self.config.compaction.tool_result_keep,
        )
        scheduler = Scheduler(self.config.limits)

        def runner_factory():
            return AgentRunner(
                self.config,
                bus=self.bus,
                trace=self.trace,
                permission_manager=self.permission_manager,
                mcp_manager=self.mcp_manager,
                task_registry=self.task_registry, scheduler=scheduler,
            )

        self.sessions = SessionManager(
            store, runner_factory=runner_factory, bus=self.bus,
            # 只有真正执行 /compact 时才创建 provider，避免无 API key 时 daemon 启动失败
            provider_factory=lambda session: runner_factory().manage_provider(
                AnthropicProvider((session.config or self.config).llm), session
            ),
        )

        server = SocketServer(self.config.host, self.config.port,self.broadcaster,trace=self.trace)
        server.on_session_disconnect = self.disconnect_session
        server.register("core.ping", self._handle_line)
        server.register("session.control", self.control_handler)
        server.register("session.usage", self.usage_handler)
        server.register("run.cancel", self.cancel_handler)
        server.register("agent.run", self.agent_run_handler)

        server.register("event.subscribe", self.subscribe_handler)
        server.register("session.create", self.session_create_handler)
        server.register("session.workflow", self.session_send_handler)
        server.register("session.send_message", self.session_send_handler)
        server.register(
            "session.get_history",
            self.session_history_handler,
        )
        server.register(
            "session.close",
            self.session_close_handler
        )

        server.register(
            "permission.respond",
            self.permission_respond_handler,
        )
        server.register(
            "session.compact",
            self.session_compact_handler,
        )
        addr=await server.start()
        logger.info("myclaude-core %s listening addr=%s", myclaude.__version__, addr)
        logger.info("trace enabled=%s", self.config.trace.enabled)

        loop = asyncio.get_running_loop()
        shutdown = asyncio.Event()

        if sys.platform == "win32":
            # Windows 的 asyncio 不支持 add_signal_handler，
            # 改用标准 signal 模块，再跨线程回投到事件循环
            def _on_signal(_signum: int, _frame: Any) -> None:
                loop.call_soon_threadsafe(shutdown.set)

            signal.signal(signal.SIGINT, _on_signal)
            signal.signal(signal.SIGBREAK, _on_signal)

        else:
            loop.add_signal_handler(signal.SIGINT, shutdown.set)
            loop.add_signal_handler(signal.SIGTERM, shutdown.set)

        await shutdown.wait()

        logger.info("shutting down")
        for run_task in list(self.running_runs):
            run_task.cancel()

        if self.running_runs:
            await  asyncio.gather(
                *self.running_runs,
                return_exceptions=True,
            )

        await self.task_registry.cancel_all()
        if self.mcp_manager is not None:
            await self.mcp_manager.stop_all()

        await server.stop()
        if self.trace is not None:
            await self.trace.stop()


    #启动coreapp
def run()->None:
    asyncio.run(coreAPP().run())
