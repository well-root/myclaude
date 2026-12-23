"""Daemon-wide slots and per-turn accounting used by every model call."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass

from myclaude.core.config import BudgetConfig, LimitConfig
from myclaude.core.llm.base import LLMProvider
from myclaude.core.llm.types import LLMResponse


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0
    calls: int = 0

    @property
    def tokens(self):
        return self.input_tokens + self.output_tokens

    def record(self, result: LLMResponse, budget: BudgetConfig) -> None:
        self.calls += 1
        u = result.usage
        if u is not None:
            inputs = u.input_tokens + u.cache_creation_input_tokens + u.cache_read_input_tokens
            self.input_tokens += inputs
            self.output_tokens += u.output_tokens
            self.cost += (inputs * budget.input_per_million +
                          u.output_tokens * budget.output_per_million) / 1_000_000

    def snapshot(self) -> dict:
        return {**asdict(self), "tokens": self.tokens}


class Scheduler:
    def __init__(self, limits: LimitConfig) -> None:
        self.limits = limits
        self.workers = asyncio.Semaphore(limits.background)
        self.models = asyncio.Semaphore(limits.model_calls)
        self.shells = asyncio.Semaphore(limits.shells)


class ManagedProvider:
    """One instance per root run, shared with its subagents and compactor."""
    def __init__(self, inner: LLMProvider, scheduler: Scheduler, budget: BudgetConfig,
                 usage: Usage, slots: asyncio.Semaphore, stop: asyncio.Event,
                 *, turn: Usage | None = None) -> None:
        self.inner = inner
        self.scheduler = scheduler
        self.budget = budget
        self.session = usage
        self.turn = turn if turn is not None else Usage()
        self.slots = slots
        self.stop = stop

    def exhausted(self) -> bool:
        b = self.budget
        return bool((b.max_tokens_per_run and self.turn.tokens >= b.max_tokens_per_run)
                    or (b.max_tokens_per_session and self.session.tokens >= b.max_tokens_per_session)
                    or (b.max_cost_per_session and self.session.cost >= b.max_cost_per_session))

    async def chat(self, *args, **kwargs) -> LLMResponse:
        # Release both slots before invoking tools, particularly spawn_agent.
        async with self.slots, self.scheduler.models:
            if self.stop.is_set():
                raise RuntimeError("Session closed")
            if self.exhausted():
                raise BudgetExceeded("budget_exceeded")
            result = await self.inner.chat(*args, **kwargs)
            self.turn.record(result, self.budget)
            self.session.record(result, self.budget)
            return result
