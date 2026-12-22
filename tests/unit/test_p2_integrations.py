from types import SimpleNamespace

import pytest

from myclaude.core.config import _apply_toml, myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.provider import AnthropicProvider


@pytest.mark.parametrize("data", [
    {"router":"typo"},
    {"long_context_chars":0},
    {"compact_model":True},
])
def test_invalid_router_is_rejected(data):
    with pytest.raises(SystemExit):
        _apply_toml(myclaudeconfig(), {"llm":data})


async def test_routing_matches_actual_model_and_event_per_call():
    selected, actual = [], []

    class Stream:
        def stream(self, **kwargs):
            actual.append(kwargs["model"])
            return self

        async def __aenter__(self):
            self.text_stream = self.text()
            return self

        async def __aexit__(self, *args):
            pass

        async def text(self):
            yield "ok"

        async def get_final_message(self):
            return SimpleNamespace(content=[], stop_reason="end_turn",
                                   usage=SimpleNamespace(input_tokens=1, output_tokens=2))

    async def record(event):
        if event.type == "llm.model_selected":
            selected.append((event.model, event.strategy))

    cfg = myclaudeconfig()
    bus = EventBus()
    bus.subscribe(record)
    _apply_toml(cfg, {"llm":{"default_model":"standard", "router":"rule_based",
                              "long_context_chars":150, "long_context_model":"large",
                              "compact_model":"summary"}})
    provider = AnthropicProvider(cfg.llm, client=SimpleNamespace(messages=Stream()))
    for run, text in [("work","short"), ("work","a"*200), ("compact","a"*200)]:
        await provider.chat([{"role":"user","content":text}], [], bus, run)
    assert actual == ["standard", "large", "summary"]
    assert selected == [(m, "rule_based") for m in actual]
