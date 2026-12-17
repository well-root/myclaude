from __future__ import annotations
from pathlib import Path
from myclaude.core.tools.base import ToolResult, WorkspaceTool
from pydantic import BaseModel,ConfigDict,Field
MAX_DEPTH=4
MAX_ENTRIES=200


class ListDirParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    path: str="."
    max_depth: int=Field(default=2,ge=1,le=MAX_DEPTH)

class ListDirTool(WorkspaceTool):
    params_model = ListDirParams
    name = "list_dir"
    max_retries = 2
    description = (
        "List the contents of a directory as a tree. "
        "Path must be relative to the current working directory. "
        "Hidden entries are included except for protected paths. "
        f"Maximum depth is {MAX_DEPTH}, maximum total entries is {MAX_ENTRIES}."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative path to the directory (default '.').",
            },
            "max_depth": {
                "type": "integer",
                "description": (
                    f"How many levels deep to recurse "
                    f"(default 2, max {MAX_DEPTH})."
                ),
            },
        },
        "required": [],
    }

    #以树结构列出内容和深度
    async def invoke(self,params:dict[str,object]) ->ToolResult:
        p=ListDirParams.model_validate(params)
        path_str=p.path
        max_depth=p.max_depth

        root = self.workspace.resolve_path(path_str)
        if not root.exists():
            raise FileNotFoundError(f"no such directory: {path_str}")
        if not root.is_dir():
            raise NotADirectoryError(f"no such directory: {path_str}")

        lines: list[str] = [str(Path(path_str)) + "/"]
        count=0

        def walk(directory:Path,depth:int,prefix:str)->None:
            nonlocal count
            if depth > max_depth or count >= MAX_ENTRIES:
                return
            entries = sorted(
                (entry for entry in directory.iterdir()
                 if self.workspace.can_access(entry.relative_to(self.workspace.root))),
                key=lambda e: (e.is_file(), e.name),
            )
            for i, entry in enumerate(entries):
                if count >= MAX_ENTRIES:
                    lines.append(f"{prefix}... (truncated)")
                    return
                connector = (
                    "└── " if i == len(entries) - 1 else "├── "
                )
                suffix = "/" if entry.is_dir() else ""
                lines.append(
                    f"{prefix}{connector}{entry.name}{suffix}"
                )
                count += 1
                if (entry.is_dir() and depth < max_depth
                        and not entry.is_symlink() and not entry.is_junction()):
                    extension = (
                        "    " if i == len(entries) - 1 else "│   "
                    )
                    walk(entry, depth + 1, prefix + extension)

        walk(root, 1, "")
        return ToolResult(content="\n".join(lines))


