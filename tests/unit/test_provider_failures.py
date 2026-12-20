import asyncio

import pytest

from myclaude.cli.commands.chat import ChatPrinter
from myclaude.cli.commands.run import StdoutPrinter
from myclaude.core.config import myclaudeconfig
from myclaude.core.events import EventBus
from myclaude.core.llm.provider import AnthropicProvider
from myclaude.core.llm.types import LLMResponse
from myclaude.core.runner import AgentRunner
from myclaude.core.transport.socket_client import IpcError, SocketClient


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("ANTHROPIC_API_KEY", "MYCLAUDE_CONFIG", "MYCLAUDE_WORKSPACE_ROOTS"):
        monkeypatch.delenv(name, raising=False)


def test_missing_key_is_a_recoverable_configuration_error():
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        AnthropicProvider("offline")


async def test_missing_key_finishes_one_run_and_next_run_can_succeed(tmp_path):
    bus = EventBus()
    events = []

    async def record(event):
        if event.type == "run.finished":
            events.append((event.run_id, event.status, event.reason))

    class LocalProvider:
        async def chat(self, **kwargs):
            return LLMResponse("end_turn", text="ok")

    bus.subscribe(record)
    runner = AgentRunner(myclaudeconfig(), bus=bus, run_dir=tmp_path / "runs")
    failed = await runner.run_and_capture("demo", run_id="missing")
    assert (failed.status, failed.reason) == ("failed", "missing_api_key")
    runner.provider = LocalProvider()
    assert (await runner.run_and_capture("again", run_id="local")).result == "ok"
    assert events == [("missing", "failed", "missing_api_key"), ("local", "success", None)]


@pytest.mark.parametrize("printer", [ChatPrinter, StdoutPrinter])
async def test_cli_explains_missing_key(printer, capsys):
    await printer().handle({"type": "run.finished", "status": "failed", "reason": "missing_api_key"})
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


async def test_real_core_survives_missing_key_and_serves_second_client(running_daemon):
    first, second = (SocketClient(*running_daemon) for _ in range(2))
    events = asyncio.Queue()
    first.on_event(events.put)
    await first.connect()
    await second.connect()
    listeners = [asyncio.create_task(c.run_event_loop()) for c in (first, second)]
    try:
        async with asyncio.timeout(5):
            sid = (await second.send_command("session.create", {}))["session_id"]
            call = await first.send_command("agent.run", {"goal": "hello", "event_topics": ["run.finished"]})
            event = await events.get()
            assert event["run_id"] == call["run_id"]
            assert (event["status"], event["reason"]) == ("failed", "missing_api_key")
            assert (await second.send_command("core.ping", {}))["server_version"]
            with pytest.raises(IpcError, match="ANTHROPIC_API_KEY"):
                await second.send_command("session.compact", {"session_id": sid})
            await second.send_command("session.send_message", {"session_id": sid, "content": "hello"})
            assert (await second.send_command("session.close", {"session_id": sid}))["status"] == "closed"
    finally:
        await first.close()
        await second.close()
        await asyncio.gather(*listeners)
