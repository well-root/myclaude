from __future__ import annotations
import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any,Literal

from myclaude.core.config import myclaudeconfig
from myclaude.core.workspace import Workspace
from myclaude.core.resources import Usage
from myclaude.core.session.checkpoints import Journal

SessionStatus = Literal["active", "waiting_for_input", "closed"]
SessionMode = Literal["one_shot", "chat"]

@dataclass
class Session:
    id:str
    mode:SessionMode
    status:SessionStatus
    title:str
    created_at:str
    updated_at:str
    run_ids:list[str]=field(default_factory=list)
    workspace: Workspace = field(default_factory=Workspace)
    config: myclaudeconfig | None = field(default=None, repr=False, compare=False)
    usage: Usage = field(default_factory=Usage, repr=False, compare=False)
    last_turn: Usage = field(default_factory=Usage, repr=False, compare=False)
    model_slots: asyncio.Semaphore | None = field(default=None, repr=False, compare=False)
    plan: str | None = field(default=None, repr=False, compare=False)
    journal: Journal = field(default_factory=Journal, repr=False, compare=False)
    # Runtime only. Child agents share the same stop signal.
    stop_requested: asyncio.Event = field(default_factory=asyncio.Event, repr=False, compare=False)

    #把sessio写成简单的dict
    def to_dict(self) -> dict[str, Any]:
        return {
            "id":self.id,
            "mode":self.mode,
            "status":self.status,
            "title":self.title,
            "created_at":self.created_at,
            "updated_at":self.updated_at,
            "run_ids":list(self.run_ids),
            "workspace_root": str(self.workspace.root),
            "usage": self.usage.snapshot(),
        }

    #还原成session对象给llm读取
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Session:
        return cls(
            id=str(data["id"]),
            mode=data["mode"],
            status=data["status"],
            title=data["title"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            run_ids=[str(x) for x in data.get("run_ids", [])],
            usage=Usage(**{k: v for k, v in data.get("usage", {}).items() if k in Usage.__annotations__}),
            workspace=Workspace(Path(data["workspace_root"])) if "workspace_root" in data else Workspace(),
        )
