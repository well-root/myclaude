from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from pydantic import BaseModel

logger = logging.getLogger(__name__)
type EventHandler = Callable[[BaseModel], Awaitable[None]]


class PermissionDeliveryError(Exception):
    """No approving client received this request."""


class EventBus:
    """Deliver locally in registration order, then forward once to the parent."""

    def __init__(self, *, parent: EventBus | None = None, session_id: str = "") -> None:
        self._parent = parent
        self._session_id = session_id
        self._subscribers: list[EventHandler] = []

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def subscribe(self, handler: EventHandler) -> None:
        if handler not in self._subscribers:
            self._subscribers.append(handler)

    def unsubscribe(self, handler: EventHandler) -> None:
        if handler in self._subscribers:
            self._subscribers.remove(handler)

    async def publish(self, event: BaseModel) -> None:
        if self._session_id and getattr(event, "session_id", None) == "":
            event = event.model_copy(update={"session_id": self._session_id})

        for handler in tuple(self._subscribers):
            try:
                await handler(event)
            except PermissionDeliveryError:
                raise
            except Exception as exc:
                logger.error(
                    "Observer %s failed for %s run_id=%s error=%s",
                    getattr(handler, "__qualname__", type(handler).__name__),
                    getattr(event, "type", type(event).__name__),
                    getattr(event, "run_id", None),
                    type(exc).__name__,
                )
        if self._parent is not None:
            await self._parent.publish(event)
