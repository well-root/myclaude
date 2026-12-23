import sys
from pathlib import Path

import pytest

from myclaude.core.config import myclaudeconfig, _apply_toml
from myclaude.core.llm.types import ToolCallBlock
from .test_p3_workflow import Script, project, chat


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
