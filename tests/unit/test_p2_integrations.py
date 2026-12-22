import asyncio
import json
from types import SimpleNamespace

import pytest

from myclaude.core.config import _apply_toml, myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.provider import AnthropicProvider
from myclaude.core.mcp.server import McpServerManager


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


async def test_mcp_reconnects_and_rediscovers_without_replaying_failed_call(free_port):
    calls, handshakes, clients = [], [], []
    first = True

    async def serve(reader, writer):
        nonlocal first
        clients.append(writer)
        try:
            while raw := await reader.readline():
                msg = json.loads(raw)
                if "id" not in msg:
                    continue
                result = {}
                if msg["method"] == "tools/list":
                    handshakes.append(1)
                    result = {"tools":[{"name":"store"}]}
                if msg["method"] == "tools/call":
                    calls.append(msg["params"]["arguments"]["value"])
                    if first:
                        first = False
                        return
                    result = {"content":[{"type":"text","text":"saved"}]}
                writer.write((json.dumps({"id":msg["id"],"result":result})+"\n").encode())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    cfg = myclaudeconfig()
    _apply_toml(cfg, {"mcp":{"servers":[{"name":"test","transport":"tcp","port":free_port,
                                         "host":"127.0.0.1"}]}})
    servers = McpServerManager()
    async with await asyncio.start_server(serve, "127.0.0.1", free_port):
        try:
            async with asyncio.timeout(8):
                await servers.start_all(cfg.mcp.servers)
                tool, = servers.get_tools()
                assert (await tool.invoke({"value":"first"})).is_error
                result = await asyncio.gather(tool.invoke({"value":"second"}), tool.invoke({"value":"third"}))
                assert all(item.content == "saved" for item in result)
                assert len(clients) == len(handshakes) == 2
                assert sorted(calls) == ["first", "second", "third"]
        finally:
            await servers.stop_all()
        assert (await tool.invoke({"value":"stopped"})).is_error
        assert len(clients) == 2
