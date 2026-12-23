import sys
from pathlib import Path

import pytest

from myclaude.core.bus.envelope import HandlerError
from myclaude.core.config import myclaudeconfig, _apply_toml
from myclaude.core.llm.types import ToolCallBlock
from myclaude.core.workspace import Workspace
from .test_p3_workflow import Script, project, chat


async def test_map_returns_symbols_and_imports_without_executing_sources(project):
    Path("logic.py").write_text("import sys\nraise RuntimeError()\nclass Parser:\n    def parse(self): pass\n")
    Path("invalid.py").write_text("def ")
    Path(".ssh").mkdir()
    Path(".ssh/private.py").write_text("class Hidden: pass")
    s = Script([ToolCallBlock("x", "repo_map", {})], "ok")
    sm, sid, _ = await chat(project, s)
    await sm.seed_message(sid, "map")
    result = s.requests[-1][2][-1]["content"][0]["content"]
    assert "Parser.parse" in result and "logic.py" in result and "sys" in result
    assert "Hidden" not in result


async def test_retrieval_is_relevant_refreshes_and_respects_opt_in(project):
    Path("logic.py").write_text("def parse_data(): pass")
    Path("noise.py").write_text("class Unrelated: pass")
    s = Script("ok", "ok")
    sm, sid, _ = await chat(project, s, retrieve=True)
    await sm.seed_message(sid, "find parse_data")
    assert "logic.py" in s.requests[0][0] and "Unrelated" not in s.requests[0][0]
    Path("logic.py").write_text("class Renamed: pass")
    await sm.seed_message(sid, "find parse_data")
    assert "logic.py" not in s.requests[1][0]
    off = Script("ok")
    other, sid, _ = await chat(project, off)
    await other.seed_message(sid, "find Renamed")
    assert "logic.py" not in off.requests[0][0]


async def test_memory_persists_only_for_same_workspace(project):
    sm, sid, _ = await chat(project, Script())
    await sm.control(sid, "/remember Use frozen dataclasses")
    with pytest.raises(HandlerError):
        await sm.control(sid, "/remember password=private_marker")
    script = Script("ok", "ok")
    other, sid, _ = await chat(project, script)
    await other.seed_message(sid, "hello")
    assert "Use frozen dataclasses" in script.requests[0][0]
    Path("branch").mkdir()
    second = await other.create("chat", workspace=Workspace(project / "branch"))
    assert "frozen" not in await other.control(second.id, "/memory")
    await other.control(sid, "/forget 1")
    await other.seed_message(sid, "hello")
    assert "frozen" not in script.requests[1][0]


# Real stdio process, deterministic protocol peer, no third-party LSP installation.
SERVER = r"""
import sys,json
def send(**data):
    raw=json.dumps(dict(jsonrpc="2.0",**data)).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n"%len(raw)+raw)
    sys.stdout.buffer.flush()
while line := sys.stdin.buffer.readline():
    length=int(line.split(b":")[1])
    assert sys.stdin.buffer.readline()==b"\r\n"
    data=json.loads(sys.stdin.buffer.read(length))
    method=data["method"]
    if method=="initialize":
        send(id=data["id"],result={"capabilities":{}})
    if method=="textDocument/didOpen":
        doc=data["params"]["textDocument"]
        assert doc["text"]=="value = 1"
        send(method="textDocument/publishDiagnostics",params={"uri":doc["uri"],"diagnostics":[{"message":"unused value"}]})
    if method in ["textDocument/definition","textDocument/references","textDocument/hover"]:
        assert data["params"]["position"]=={"line":0,"character":1}
        loc={"uri":doc["uri"],"range":{"start":{"line":0,"character":0},"end":{"line":0,"character":5}}}
        send(id=data["id"],result={"contents":"value: int"} if method.endswith("hover") else [loc])
    if method=="shutdown": send(id=data["id"],result=None)
    if method=="exit": break
"""


@pytest.mark.parametrize("action,expected", [("definition","demo.py"), ("references","demo.py"),
                                              ("hover","value: int"), ("diagnostics","unused value")])
async def test_local_language_server(project, action, expected):
    Path("demo.py").write_text("value = 1")
    query = ToolCallBlock("l", "lsp", {"path":"demo.py","action":action,"line":1,"column":2})
    s = Script([query], "ok")
    sm, sid, _ = await chat(project, s, lsp_command=[sys.executable,"-I","-c",SERVER])
    await sm.seed_message(sid, "inspect")
    assert expected in s.requests[-1][2][-1]["content"][0]["content"]


def test_untrusted_relative_language_executable_rejected():
    with pytest.raises(SystemExit):
        _apply_toml(myclaudeconfig(), {"workflow":{"lsp_command":["./server"]}})


async def test_chinese_query_with_embedded_identifier_retrieves_symbol(project):
    Path("parser.py").write_text("class RequestParser: pass")
    script = Script("ok")
    sm, sid, _ = await chat(project, script, retrieve=True)
    await sm.seed_message(sid, "帮我看看RequestParser的实现")
    assert "parser.py:1 RequestParser" in script.requests[0][0]
