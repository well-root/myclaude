from __future__ import annotations

import asyncio
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from myclaude.core.trace.privacy import sanitize
from myclaude.core.trace.record import TraceRecord


class TraceWriter:
    def __init__(self, path: Path, *, include_payload: bool = False,
                 max_bytes: int = 10 * 1024 * 1024, backups: int = 5) -> None:
        self.path = path
        self.include_payload = include_payload
        self.max_bytes = max_bytes
        self.backups = backups
        self.queue: asyncio.Queue[TraceRecord] = asyncio.Queue(maxsize=2048)
        self.task: asyncio.Task[None] | None = None
        self.dropped = 0

    async def start(self) -> None:
        if self.task is None or self.task.done():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.task = asyncio.create_task(self.drain())

    async def stop(self) -> None:
        if self.task is not None:
            await self.queue.join()
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    def emit(self, record: TraceRecord) -> None:
        if self.queue.full():
            self.dropped += 1
            return
        try:
            clean = sanitize(record.data, include_payload=self.include_payload)
        except (TypeError, ValueError, RecursionError):
            self.dropped += 1
            return
        self.queue.put_nowait(record.model_copy(update={"data": clean}))

    async def drain(self) -> None:
        handler = RotatingFileHandler(self.path, maxBytes=self.max_bytes, delay=True,
                                      backupCount=self.backups, encoding="utf-8")
        try:
            while True:
                record = await self.queue.get()
                try:
                    handler.emit(logging.LogRecord("trace", logging.INFO, "", 0,
                                                   record.model_dump_json(), (), None))
                except (OSError, TypeError, ValueError, RecursionError):
                    # Keep consuming the queue without logging the rejected payload.
                    self.dropped += 1
                finally:
                    self.queue.task_done()
        finally:
            handler.close()
