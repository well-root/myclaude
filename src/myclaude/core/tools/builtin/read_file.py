from __future__ import annotations
from myclaude.core.tools.base import ToolResult, WorkspaceTool
#超过512kb就要截断
_MAX_BYTES=512*1024 #512kb

class ReadFileTool(WorkspaceTool):
    name="read_file"
    max_retries = 2
    description = (
        "Read the text content of a file. "
        "Path must be relative to the current working directory. "
        "Files larger than 512 KB are truncated."
    )

    input_schema :dict[str,object]={
        "type": "object",
        "properties" : {
            "path" : {
                "type": "string",
                "description": "Relative path to the file (relative to current working directory).",
            }
        },
        "required": ["path"],
    }

    #读取文件超过512kb直接截断
    async def invoke(self,params:dict[str,object]) ->ToolResult:
        path_str = str(params["path"])

        path = self.workspace.resolve_path(path_str)
        raw=path.read_bytes()#读取操作
        truncated=len(raw)>_MAX_BYTES
        text=raw[:_MAX_BYTES].decode("utf-8",errors="replace")
        if truncated:
            text+="\n[truncated]"

        return ToolResult(content=text)

