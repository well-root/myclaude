"""Import model types without loading the provider SDK in the CLI."""
from typing import TYPE_CHECKING

from myclaude.core.llm.base import LLMProvider
from myclaude.core.llm.types import LLMResponse, ToolCallBlock, UsageStats

if TYPE_CHECKING:
    from myclaude.core.llm.provider import AnthropicProvider

__all__ = ["AnthropicProvider", "LLMProvider", "LLMResponse", "ToolCallBlock", "UsageStats"]


def __getattr__(name: str):
    if name == "AnthropicProvider":
        from myclaude.core.llm.provider import AnthropicProvider
        return AnthropicProvider
    raise AttributeError(name)
