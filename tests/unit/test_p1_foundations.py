from types import SimpleNamespace as NS

import pytest

from myclaude.core.context import ExecutionContext
from myclaude.core.events import EventBus
from myclaude.core.llm.provider import AnthropicProvider
from myclaude.core.llm.types import LLMResponse, ToolCallBlock, UsageStats
from myclaude.core.loop import AgentLoop
from myclaude.core.tools import ToolRegistry


@pytest.mark.parametrize("reason", ["max_tokens", "refusal", "pause_turn", "unknown_value", None])
async def test_stop_reason_never_silently_succeeds(reason):
    class Stream:
        def stream(self, **kwargs):
            return self

        async def __aenter__(self):
            self.text_stream = self.text()
            return self

        async def __aexit__(self, *args):
            pass

        async def text(self):
            yield "part"

        async def get_final_message(self):
            return NS(content=[NS(type="tool_use", id="t", name="write_file", input={})],
                      stop_reason=reason, usage=NS(input_tokens=3, output_tokens=2))

    provider = AnthropicProvider("test", client=NS(messages=Stream()))
    context = ExecutionContext("r", "g", 3)
    await AgentLoop(provider, ToolRegistry(), EventBus()).run(context)
    assert context.status == "failed" and context.reason == (reason or "unknown_stop")
    assert context.step == 1
    assert context.messages[-1]["content"] == [{"type": "text", "text": "part"}]
