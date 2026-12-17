from __future__ import annotations
import asyncio
import logging
import fnmatch
import uuid
from dataclasses import dataclass
from pydantic import BaseModel
#吧所有的订阅都遍历 然后按照过滤后的消息 推送
from myclaude.core.bus.envelope import EventPushEnvelope
from myclaude.core.events.bus import PermissionDeliveryError
import datetime
from myclaude.core.trace.record import TraceRecord
from myclaude.core.trace.writer import TraceWriter

def _now()->str:
    return datetime.datetime.now(datetime.UTC).isoformat()

logger = logging.getLogger(__name__)

@dataclass
class Subscription:
    sub_id: str
    writer:asyncio.StreamWriter
    topics: list[str]
    scope:str
    owner_session: str | None = None


class IpcEventBroadcaster:
    def __init__(self,*,trace:TraceWriter|None=None)->None:
        self.subscriptions: list[Subscription] = []
        self.trace = trace

    #注册订阅返回id
    def subscribe(
            self,
            writer: asyncio.StreamWriter,
            topics: list[str],
            scope: str="global",
            *,
            owner_session: str | None = None,
    )->str:
        for sub in self.subscriptions:
            if (sub.writer is writer and sub.scope == scope and sub.topics == topics
                    and sub.owner_session == owner_session):
                return sub.sub_id
        sub_id = f"sub-{uuid.uuid4().hex[:8]}"
        sub = Subscription(
            sub_id=sub_id, writer=writer, topics=topics, scope=scope, owner_session=owner_session
        )
        self.subscriptions.append(sub)
        return sub_id

    #删除指定的订阅
    def unsubscribe(self,writer: asyncio.StreamWriter)->None:
        self.subscriptions=[s for s in self.subscriptions if s.writer is not writer]


    def unsubscribe_id(self, sub_id: str) -> None:
        self.subscriptions = [s for s in self.subscriptions if s.sub_id != sub_id]

    # 按范围和主题筛选，同一连接即使有重叠的订阅也只发送一次。
    async def handle(self,event:BaseModel)->None:
        event_dict = event.model_dump()
        event_type:str =event_dict.get("type","")
        run_id:str |None =(event_dict.get("run_id") or None)

        session_id = event_dict.get("session_id")
        approval = event_type == "permission.requested"
        # 先保留本次投递的快照，再释放已结束的范围。即使订阅者不关心结束事件也要释放。
        current = tuple(self.subscriptions)
        if event_type in ("run.finished", "subagent.finished", "session.closed"):
            scope = f"session:{session_id}" if event_type == "session.closed" else f"run:{run_id}"
            self.subscriptions = [
                sub for sub in current
                if not (
                    (sub.scope == scope and sub.owner_session in (None, session_id))
                    or (event_type == "session.closed" and sub.owner_session == session_id)
                )
            ]
        delivered = set()
        for sub in current:
            if sub.owner_session is not None and sub.owner_session != session_id:
                continue
            if sub.writer in delivered or not self.matches_topic(event_type, sub.topics):
                continue
            if not self.matches_scope(run_id, sub.scope, session_id):
                continue
            if approval and sub.scope == "global":
                continue

            try:
                envelope = EventPushEnvelope(event=event_dict)
                sub.writer.write(envelope.model_dump_json().encode() + b"\n")
                async with asyncio.timeout(2):
                    await sub.writer.drain()
                delivered.add(sub.writer)

                # 埋点 ②：只记谁收到了什么类型
                if self.trace is not None:
                    self.trace.emit(
                        TraceRecord(
                            ts=_now(),
                            direction="CORE→CLIENT",
                            layer="ipc",
                            kind="push",
                            run_id=run_id,
                            client_id=str(
                                sub.writer.get_extra_info(
                                    "peername", "<unknown>"
                                )
                            ),
                            data={
                                "sub_id": sub.sub_id,
                                "event_type": event_type,
                            },
                        )
                    )



            except (OSError, RuntimeError):
                logger.debug("Dropped disconnected or slow subscriber %s", sub.sub_id)
                self.unsubscribe(sub.writer)
                sub.writer.close()

        if approval and not delivered:
            raise PermissionDeliveryError("Approval request could not be delivered")

    # 过滤 , 匹配想要的started and finished
    @staticmethod
    def matches_topic(event_type:str, topics:list[str]) -> bool:
        return any(
            fnmatch.fnmatch(event_type, pattern) for pattern in topics
        )


    @staticmethod
    def matches_scope(
        run_id: str | None, scope: str, session_id: str | None = None
    ) -> bool:
        if scope == "global":
            return True
        if scope.startswith("session:"):
            return bool(session_id) and scope == f"session:{session_id}"
        return bool(run_id) and scope == f"run:{run_id}"
