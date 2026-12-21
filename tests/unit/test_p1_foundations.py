import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from myclaude.core.config import _apply_toml, myclaudeconfig
from myclaude.core.context import ExecutionContext
from myclaude.core.events import EventBus
from myclaude.core.llm.provider import AnthropicProvider
from myclaude.core.llm.types import LLMResponse, ToolCallBlock, UsageStats
from myclaude.core.loop import AgentLoop
from myclaude.core.tools import ToolRegistry
from myclaude.core.trace.record import TraceRecord
from myclaude.core.trace.writer import TraceWriter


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


def test_trace_default_and_sample_config():
    import tomllib
    from pathlib import Path

    cfg = myclaudeconfig()
    assert not cfg.trace.include_llm_payload
    sample = Path(__file__).resolve().parents[2] / "config.toml"
    _apply_toml(cfg, tomllib.loads(sample.read_text(encoding="utf-8")))
    assert not cfg.trace.include_llm_payload


def test_repo_cannot_redirect_trusted_config_or_logs(tmp_path, monkeypatch):
    from myclaude.core import config

    repo = tmp_path / "repo"
    (repo / ".myclaude").mkdir(parents=True)
    monkeypatch.chdir(repo)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("MYCLAUDE_CONFIG", "MYCLAUDE_LOG_FILE", "MYCLAUDE_TRACE_FILE",
                "MYCLAUDE_TRACE_INCLUDE_LLM_PAYLOAD", "MYCLAUDE_PORT", "MYCLAUDE_MAX_STEPS"):
        monkeypatch.delenv(key, raising=False)
    (repo / ".myclaude/config.toml").write_text(
        '[core]\nport=1111\n[logging]\nfile="repo.log"\n[trace]\ninclude_llm_payload=true\n'
    )
    monkeypatch.setattr(config, "dotenv_values", lambda _: {
        "MYCLAUDE_TRACE_FILE": "repo.jsonl", "myclaude_trace_include_llm_payload": "true",
        "MYCLAUDE_MAX_STEPS": "13",
    })
    settings = config.get_config()
    assert settings.agent.max_steps == 13
    assert settings.port == myclaudeconfig().port
    assert settings.logging.file == myclaudeconfig().logging.file
    assert settings.trace == myclaudeconfig().trace


async def test_bad_trace_record_cannot_block_shutdown(tmp_path):
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path, include_payload=True)
    await writer.start()
    for data in ({"bad": object()}, {"step": 3}):
        writer.emit(TraceRecord(ts="t", direction="CORE", layer="event", kind="event", data=data))
    await asyncio.wait_for(writer.stop(), 2)
    assert writer.dropped == 1
    assert json.loads(path.read_text())["data"] == {"step": 3}


async def test_trace_content_privacy_and_rotation(tmp_path):
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path, include_payload=False, max_bytes=600, backups=2)
    await writer.start()
    for i in range(15):
        writer.emit(TraceRecord(ts="now", direction="CORE", layer="event", kind="event",
                                data={"type": "llm.token", "token": "sample_marker", "step": i}))
    await writer.stop()
    files = list(tmp_path.glob("trace.jsonl*"))
    assert 1 < len(files) <= 3
    assert all("sample_marker" not in f.read_text() for f in files)
    assert "llm.token" in path.read_text()


async def test_trace_redacts_nested_credentials_without_changing_inputs(tmp_path):
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path, include_payload=True)
    await writer.start()
    params = {"password":"private_value", "text":"Authorization: Bearer sample_value"}
    writer.emit(TraceRecord(ts="now", direction="CORE", layer="event", kind="event", data=params))
    await writer.stop()
    assert "private_value" not in path.read_text() and "sample_value" not in path.read_text()
    assert params["password"] == "private_value"


async def test_trace_default_removes_user_text_across_layers(tmp_path):
    path = tmp_path/"trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()
    for layer in ("event","ipc","llm"):
        writer.emit(TraceRecord(ts="t", direction="CORE", layer=layer, kind="command",
                                data={"params":{"goal":"private text"}, "text":"private text",
                                      "message_count":2, "content":"private text"}))
    await writer.stop()
    rows = path.read_text(encoding="utf8")
    assert "private text" not in rows and rows.count("message_count") == 3
