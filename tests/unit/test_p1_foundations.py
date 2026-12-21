import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from myclaude.core.config import _apply_toml, get_workspace_config, myclaudeconfig
from myclaude.core.context import ExecutionContext
from myclaude.core.events import EventBus
from myclaude.core.llm.provider import AnthropicProvider
from myclaude.core.llm.types import LLMResponse, ToolCallBlock, UsageStats
from myclaude.core.loop import AgentLoop
from myclaude.core.runner import AgentRunner
from myclaude.core.session import SessionManager, SessionStore
from myclaude.core.tools import ToolRegistry
from myclaude.core.trace.record import TraceRecord
from myclaude.core.trace.writer import TraceWriter
from myclaude.core.workspace import Workspace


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


def test_trace_default_and_mcp_table():
    import tomllib
    from pathlib import Path

    cfg = myclaudeconfig()
    assert not cfg.trace.include_llm_payload
    sample = Path(__file__).resolve().parents[2] / "config.toml"
    _apply_toml(cfg, tomllib.loads(sample.read_text(encoding="utf-8")))
    assert not cfg.trace.include_llm_payload
    _apply_toml(cfg, {"mcp": {"servers": [{"name": "x", "command": "test"}]}})
    assert cfg.mcp.servers[0].command == "test"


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


def test_mcp_is_independent_and_project_cannot_autostart(tmp_path, monkeypatch):
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"mcp": {"servers": [{"name": "tcp", "transport": "tcp", "port": 1234}]}})
    assert cfg.mcp.servers[0].port == 1234
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(tmp_path))
    monkeypatch.delenv("MYCLAUDE_CONFIG", raising=False)
    project = tmp_path / "repo"
    (project / ".myclaude").mkdir(parents=True)
    (project / ".myclaude/config.toml").write_text('[[mcp.servers]]\nname="untrusted"\ncommand="test"\n')
    assert not get_workspace_config(Workspace(project)).mcp.servers


@pytest.mark.parametrize("server", [
    {"name":"a"}, {"name":"a","command":"x","args":[1]}, {"name":"x","transport":"tcp","port":0},
    {"name":"a","command":"x","typo": True}
])
def test_bad_server_is_rejected(server):
    with pytest.raises(SystemExit, match="mcp.servers"):
        _apply_toml(myclaudeconfig(), {"mcp":{"servers":[server]}})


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


async def test_summary_survives_followup_and_preserves_raw_thread(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    config = myclaudeconfig()
    config.compaction.auto_threshold = .6
    prompts = {}

    class Provider:
        async def chat(self, *, messages, run_id, step, **kwargs):
            prompts[run_id, step] = str(messages)
            if run_id == "compact":
                return LLMResponse("end_turn", text="summary of earlier work")
            if run_id == "first" and step == 1:
                return LLMResponse("tool_use", usage=UsageStats(9, 3, context_pct=.7),
                                   tool_calls=[ToolCallBlock("t", "list_dir", {"path":"."})])
            return LLMResponse("end_turn", text="latest result")

    store = SessionStore(tmp_path / "sessions")
    sm = SessionManager(store, lambda: AgentRunner(config, provider=Provider()), EventBus(), provider=Provider())
    s = await sm.create("chat")
    await sm.seed_message(s.id, "original query", run_id="first")
    await sm.seed_message(s.id, "next question", run_id="second")
    prompt = prompts["second", 1]
    assert "summary of earlier work" in prompt and "original query" not in prompt
    assert prompt.count("latest result") == 1 and "next question" in prompt
    await sm.compact(s.id)
    assert "original query" in str(await sm.get_history(s.id))
    await sm.seed_message(s.id, "last question", run_id="third")
    assert "next question" not in prompts["third", 1]
    assert "last question" in prompts["third", 1]


async def test_compaction_filters_credentials_on_input_and_output(tmp_path):
    from myclaude.core.compact.compactor import Compactor

    requests = []

    class Provider:
        async def chat(self, **kwargs):
            requests.append(kwargs["messages"])
            return LLMResponse("end_turn", text="keep README.md, password=output_marker")

    history = [{"role": "user", "content": "README.md Authorization: Basic input_marker"}]
    compactor = Compactor(EventBus(), tmp_path, "chat")
    result = await compactor.compact_messages(history, Provider(), focus="api_key=focus_marker")
    assert result is not None
    assert "input_marker" not in str(requests) and "focus_marker" not in str(requests)
    assert "README.md" in result.summary_text and "output_marker" not in result.summary_text
    assert "input_marker" in history[0]["content"]


async def test_real_mcp_tcp_tool_discovery_and_failure_cleanup(free_port):
    from myclaude.core.mcp.server import McpServerManager
    closed = asyncio.Event()

    async def serve(reader, writer):
        try:
            while raw := await reader.readline():
                msg = json.loads(raw)
                if "id" not in msg:
                    continue
                result = {"tools":[{"name":"demo"}]} if msg["method"] == "tools/list" else {}
                if msg["method"] == "tools/call":
                    result = {"content":[{"type":"text","text":"tcp-ok"}]}
                reply = {"id":msg["id"],"result":result}
                writer.write((json.dumps(reply)+"\n").encode())
                await writer.drain()
        finally:
            writer.close()
            closed.set()

    cfg = myclaudeconfig()
    _apply_toml(cfg, {"mcp":{"servers":[{"name":"local","transport":"tcp","host":"127.0.0.1","port":free_port}]}})
    async with await asyncio.start_server(serve, "127.0.0.1", free_port):
        servers = McpServerManager()
        try:
            await servers.start_all(cfg.mcp.servers)
            tool, = servers.get_tools()
            assert tool.name == "local__demo"
            assert (await tool.invoke({})).content == "tcp-ok"
        finally:
            await servers.stop_all()
        await asyncio.wait_for(closed.wait(), 2)
        assert servers.get_tools() == []


async def test_real_stdio_tool(tmp_path):
    import sys
    from myclaude.core.mcp.server import McpServerManager
    fake = tmp_path / "fixture.py"
    fake.write_text("""import sys, json
for line in sys.stdin:
    row = json.loads(line)
    if 'id' not in row:
        continue
    result = {'tools':[{'name':'echo'}], 'content':[{'type':'text','text':'stdio-ok'}]}
    print(json.dumps({'id':row['id'], 'result':result}), flush=True)
""", encoding="utf8")
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"mcp":{"servers":[{"name":"demo", "command":sys.executable, "args":["-B",str(fake)]}]}})
    servers = McpServerManager()
    try:
        await servers.start_all(cfg.mcp.servers)
        tool, = servers.get_tools()
        assert (await tool.invoke({})).content == "stdio-ok"
    finally:
        await servers.stop_all()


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
