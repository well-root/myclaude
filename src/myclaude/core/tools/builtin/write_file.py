"""Text edits with a per-invocation snapshot for approval and conflict detection."""
from __future__ import annotations

import asyncio
import difflib
import os
import stat
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from myclaude.core.tools.base import PreparedAction, ReviewedTool, ToolResult
from myclaude.core.trace.privacy import redact

MAX_BYTES = 1024 * 1024
_PREVIEW_LIMIT = 12000


class WriteFileParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1)
    content: str


def _read(path: Path) -> bytes | None:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(data) > MAX_BYTES or b"\0" in data:
        raise ValueError("Only UTF-8 text files up to 1 MiB can be edited")
    return data


def safe_preview(text: str) -> str:
    return "".join(c if c in "\n\t" or c.isprintable() else repr(c)[1:-1] for c in redact(text))


def _diff(name: str, before: bytes | None, after: bytes) -> str:
    old = (before or b"").decode("utf-8")
    new = after.decode("utf-8")
    lines = difflib.unified_diff(
        redact(old).splitlines(keepends=True), redact(new).splitlines(keepends=True),
        fromfile="a/" + name if before is not None else "/dev/null", tofile="b/" + name,
    )
    chunks = []
    length = 0
    for line in lines:
        chunks.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
        length += len(chunks[-1])
        if length > _PREVIEW_LIMIT:
            break
    diff = "".join(chunks) or "(no visible text difference after redaction)"
    if len(diff) > _PREVIEW_LIMIT:
        diff = diff[:_PREVIEW_LIMIT] + "\n[diff truncated]"
    return safe_preview(f"path={name!r} ({len(before or b'')} -> {len(after)} bytes)\n{diff}")


class WriteFileTool(ReviewedTool):
    params_model = WriteFileParams
    name = "write_file"
    description = "Create or overwrite a workspace UTF-8 text file up to 1 MiB."
    input_schema = WriteFileParams.model_json_schema()

    def _content(self, params, before: bytes | None) -> bytes:
        return params.content.encode("utf-8")

    async def prepare(self, params: dict[str, object]) -> PreparedAction:
        request = self.params_model.model_validate(params)
        path = self.workspace.resolve_path(request.path)
        before = _read(path)
        after = self._content(request, before)
        if len(after) > MAX_BYTES or b"\0" in after:
            raise ValueError("Only UTF-8 text up to 1 MiB can be written")
        preview = await asyncio.to_thread(_diff, request.path, before, after)

        async def execute() -> ToolResult:
            if self.workspace.resolve_path(request.path) != path:
                raise PermissionError("Target changed")
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".myclaude-",
                                             delete_on_close=False) as stream:
                stream.write(after)
                stream.close()
                if self.workspace.resolve_path(request.path) != path or _read(path) != before:
                    return ToolResult("File changed during approval. Read it again.", True, "conflict")
                if before is not None:
                    os.chmod(stream.name, stat.S_IMODE(path.stat().st_mode))
                os.replace(stream.name, path)
            return ToolResult(f"wrote {len(after)} bytes to {request.path}")

        return PreparedAction(preview, execute)
