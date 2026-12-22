from __future__ import annotations

import asyncio
import codecs

from pydantic import BaseModel, ConfigDict, Field

from myclaude.core.tools.base import ToolResult, WorkspaceTool

_MAX_BYTES = 512 * 1024


class ReadParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    offset: int = Field(1, ge=1, description="First line number (1-based)")
    limit: int | None = Field(None, ge=1, description="Maximum lines")
    byte_offset: int | None = Field(None, ge=0, description="Use the previous page's byte cursor")


class ReadFileTool(WorkspaceTool):
    name = "read_file"
    max_retries = 2
    params_model = ReadParams
    description = "Read a text file by line or byte cursor, up to 512 KiB per page."
    input_schema = ReadParams.model_json_schema()

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return await asyncio.to_thread(self._page, params)

    def _page(self, params: dict[str, object]) -> ToolResult:
        path = self.workspace.resolve_path(str(params["path"]))
        p = ReadParams.model_validate(params)
        if p.byte_offset is not None and p.offset != 1:
            return ToolResult("Use offset or byte_offset, not both", True, "schema_error")
        with path.open("rb") as stream:
            if p.byte_offset is not None:
                stream.seek(p.byte_offset)
            else:
                remaining = p.offset - 1
                while remaining:
                    part = stream.readline(65536)
                    if not part:
                        return ToolResult("")
                    if part.endswith(b"\n"):
                        remaining -= 1
            start = stream.tell()
            data = bytearray()
            lines = 0
            while len(data) < _MAX_BYTES and (p.limit is None or lines < p.limit):
                part = stream.readline(_MAX_BYTES - len(data))
                if not part:
                    break
                data.extend(part)
                lines += 1
            more = bool(stream.read(1))
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        text = decoder.decode(data, final=not more)
        if more:
            cursor = start + len(data) - len(decoder.getstate()[0])
            next_line = f"offset={p.offset + lines} or " if p.byte_offset is None and data.endswith(b"\n") else ""
            text += f"\n[truncated] continue with {next_line}byte_offset={cursor}"
        return ToolResult(text)
