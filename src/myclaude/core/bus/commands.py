from __future__ import annotations
from typing import Literal, Annotated,Any

from pydantic import BaseModel, Discriminator
from myclaude.core.session.model import SessionMode,SessionStatus

class PingCommand(BaseModel):
    type:Literal["core.ping"]="core.ping"
    client:str

class PongResult(BaseModel):
    server_version:str
    uptime_ms:int
    received_at:str
    supports_workspace: bool = True

class AgentRunCommand(BaseModel):
    type:Literal["agent.run"]="agent.run"
    goal:str
    workspace_root: str | None = None
    event_topics: list[str] | None = None


class AgentRunResult(BaseModel):
    run_id:str
    workspace_root: str

class EventSubscriberCommand(BaseModel):
    type:Literal["event.subscribe"]="event.subscribe"
    topic:list[str] #定义得如["step.*"]模式
    scope: str
    replay_from_run:str | None=None

class EventSubscriberResult(BaseModel):
    subscriber_id: str | None
    replayed_count:int=0

class SessionCreateCommand(BaseModel):
    type: Literal["session.create"] = "session.create"
    mode: SessionMode = "chat"
    title: str = ""
    workspace_root: str | None = None


class SessionCreateResult(BaseModel):
    session_id: str
    status: SessionStatus
    workspace_root: str


class SessionSendMessageCommand(BaseModel):
    type: Literal["session.send_message"] = "session.send_message"
    session_id: str
    content: str


class SessionSendMessageResult(BaseModel):
    run_id: str


class SessionGetHistoryCommand(BaseModel):
    type: Literal["session.get_history"] = "session.get_history"
    session_id: str


class SessionGetHistoryResult(BaseModel):
    messages: list[dict[str, Any]]


class SessionCloseCommand(BaseModel):
    type: Literal["session.close"] = "session.close"
    session_id: str


class SessionCloseResult(BaseModel):
    status: SessionStatus


class PermissionRespondCommand(BaseModel):
    type: Literal["permission.respond"] = "permission.respond"
    tool_use_id: str
    # "allow_once" | "always_allow" | "deny_once" | "always_deny"
    decision: Literal["allow_once", "always_allow", "deny_once", "always_deny"]


class PermissionRespondResult(BaseModel):
    ok: bool = True



class SessionCompactCommand(BaseModel):
    type: Literal["session.compact"] = "session.compact"
    session_id: str
    focus: str = ""


class SessionCompactResult(BaseModel):
    summary_tokens: int
    saved_tokens: int


#根据type()来决定类型的判别联合
Command=Annotated[
    PingCommand
    |AgentRunCommand
    |EventSubscriberCommand
    |SessionCreateCommand
    |SessionSendMessageCommand
    |SessionGetHistoryCommand
    |SessionCloseCommand
    |PermissionRespondCommand
    |SessionCompactCommand,
    Discriminator("type"),
]


