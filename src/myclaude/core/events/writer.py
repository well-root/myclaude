from __future__ import annotations

import json
from pathlib import Path
from typing import IO

from pydantic import BaseModel

from myclaude.core.events.bus import EventBus
from myclaude.core.trace.privacy import sanitize


class EventWriter:
    """Own the file and its subscription for the same lifetime."""

    def __init__(self, path: Path, *, run_id: str | None = None, include_payload: bool = False) -> None:
        self.include_payload = include_payload
        self._path = path
        self._run_id = run_id
        self._file: IO[str] | None = None
        self._bus: EventBus | None = None

    async def __aenter__(self) -> EventWriter:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self._path.open("a", encoding="utf-8")
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._bus is not None:
            self._bus.unsubscribe(self.handle)
            self._bus = None
        if self._file is not None:
            self._file.close()
            self._file = None

    async def handle(self, event: BaseModel) -> None:
        if self._file is None:
            return
        # 子代理的事件会经过父总线，但只写入子代理自己的日志。
        if self._run_id is not None and getattr(event, "run_id", None) != self._run_id:
            return
        data = sanitize(event.model_dump(mode="json"), include_payload=self.include_payload)
        self._file.write(json.dumps(data, ensure_ascii=False) + "\n")
        self._file.flush()

    def subscribe(self, bus: EventBus) -> None:
        if self._bus is not None:
            self._bus.unsubscribe(self.handle)
        self._bus = bus
        bus.subscribe(self.handle)
