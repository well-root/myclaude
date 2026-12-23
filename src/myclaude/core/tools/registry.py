from __future__ import annotations

import asyncio

from myclaude.core.tools.base import BaseTool, WorkspaceTool
from myclaude.core.workspace import Workspace


READ_ONLY = frozenset({"read_file", "list_dir", "grep", "glob", "repo_map"})


class ToolRegistry:
    """All tools in a run use one workspace for both permissions and execution."""

    def __init__(
        self, workspace: Workspace | None = None, *, stop_requested: asyncio.Event | None = None
    ) -> None:
        self.workspace = workspace
        self.stop_requested = stop_requested or asyncio.Event()
        self._tools: dict[str, BaseTool] = {}

    def register(self, tool: BaseTool) -> None:
        if isinstance(tool, WorkspaceTool):
            if self.workspace is not None and self.workspace != tool.workspace:
                raise ValueError("tool belongs to a different workspace")
            self.workspace = tool.workspace
        self._tools[tool.name] = tool

    def get(self, name: str) -> BaseTool | None:
        return self._tools.get(name)

    def tool_schemas(self) -> list[dict[str, object]]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in self._tools.values()
        ]
