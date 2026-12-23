"""One bounded stdio LSP session per query, with no shell or server-initiated actions."""
import asyncio
import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pydantic import BaseModel, ConfigDict, Field

from myclaude.core.shell import _LOCAL_ENV
from myclaude.core.tools.base import ToolResult, WorkspaceTool
from myclaude.core.tools.builtin.write_file import safe_preview


class Query(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    path: str
    action: Literal["definition", "references", "hover", "diagnostics"]
    line: int = Field(1, ge=1)
    column: int = Field(1, ge=1)


class Client:
    def __init__(self, proc, uri):
        self.proc, self.uri = proc, uri
        self.diagnostics = None

    async def send(self, **message):
        body = json.dumps({"jsonrpc": "2.0", **message}).encode()
        self.proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        await self.proc.stdin.drain()

    async def receive(self, request):
        stream = self.proc.stdout
        for _ in range(100):
            if request is None and self.diagnostics is not None:
                return self.diagnostics
            header = await stream.readuntil(b"\r\n\r\n")
            size = next((int(line.split(b":", 1)[1]) for line in header.splitlines()
                         if line.lower().startswith(b"content-length:")), -1)
            if not 0 < size <= 2**20:
                raise ValueError("Invalid LSP frame")
            msg = json.loads(await stream.readexactly(size))
            if "method" in msg:
                if "id" in msg:
                    await self.send(id=msg["id"], error={"code":-32601, "message":"Unsupported"})
                elif msg["method"] == "textDocument/publishDiagnostics":
                    data = msg["params"]
                    if data["uri"] == self.uri:
                        self.diagnostics = data["diagnostics"]
            elif request is not None and msg.get("id") == request:
                if "error" in msg:
                    raise ValueError("Language server rejected request")
                return msg.get("result")
        raise ValueError("Too many server messages")

    async def query(self, root, q, text):
        await self.send(id=1, method="initialize", params={
            "processId":None, "rootUri":root.as_uri(), "capabilities":{
                "textDocument":{"diagnostic":{}, "publishDiagnostics":{}},
                "general":{"positionEncodings":["utf-16"]}}})
        capabilities = (await self.receive(1)).get("capabilities", {})
        await self.send(method="initialized", params={})
        document = {"uri": self.uri}
        await self.send(method="textDocument/didOpen", params={
            "textDocument":{**document, "languageId":"python", "version":1, "text":text}})
        if q.action == "diagnostics" and capabilities.get("diagnosticProvider") is None:
            return await self.receive(None)
        params = {"textDocument":document}
        action = q.action
        if action == "diagnostics":
            action = "diagnostic"
        else:
            params["position"] = {"line":q.line-1, "character":q.column-1}
        if action == "references":
            params["context"] = {"includeDeclaration":True}
        await self.send(id=2, method="textDocument/" + action, params=params)
        result = await self.receive(2)
        return result.get("items", []) if action == "diagnostic" else result


class LspTool(WorkspaceTool):
    name = "lsp"
    description = "Query Python definitions, references, hover or diagnostics. 1-based line and UTF-16 column."
    params_model = Query
    input_schema = Query.model_json_schema()

    def __init__(self, workspace, command):
        super().__init__(workspace)
        self.command = command

    def _locations(self, result):
        for loc in (result if isinstance(result, list) else [result])[:100]:
            if not loc:
                continue
            uri = urlsplit(loc.get("uri") or loc["targetUri"])
            if uri.scheme != "file" or uri.netloc:
                continue
            try:
                rel = Path(url2pathname(uri.path)).relative_to(self.workspace.root)
                path = self.workspace.resolve_path(rel)
            except (ValueError, OSError, RuntimeError):
                continue
            if path.is_file():
                pos = (loc.get("range") or loc["targetRange"])["start"]
                yield f"{rel.as_posix()}:{pos['line']+1}:{pos['character']+1}"

    async def invoke(self, params):
        q = Query.model_validate(params)
        file = self.workspace.resolve_path(q.path)
        if file.suffix != ".py" or not file.is_file() or file.stat().st_size > 1048576:
            return ToolResult("Expected a Python file up to 1 MiB", True, "validation_error")
        text = await asyncio.to_thread(file.read_text, encoding="utf-8-sig")
        env = {k:v for k,v in os.environ.items() if k.upper() in _LOCAL_ENV}
        proc = await asyncio.create_subprocess_exec(
            *self.command, cwd=self.workspace.root, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            async with asyncio.timeout(15):
                client = Client(proc, file.as_uri())
                result = await client.query(self.workspace.root, q, text)
                if q.action in ("definition", "references"):
                    output = "\n".join(self._locations(result))
                else:
                    output = json.dumps(result, ensure_ascii=False)
                await client.send(id=3, method="shutdown", params=None)
                await client.receive(3)
                await client.send(method="exit", params=None)
                return ToolResult(safe_preview(output)[:12000] or "No locations")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()
