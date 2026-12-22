"""Workspace-scoped path index and bounded, literal text search."""
from __future__ import annotations

import asyncio
import os
from fnmatch import fnmatchcase
from functools import lru_cache
from itertools import islice
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from myclaude.core.tools.base import ToolResult, WorkspaceTool
from myclaude.core.workspace import Workspace

_SKIP = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
                   ".mypy_cache", ".ruff_cache", ".idea"})
_MAX_ENTRIES = 20000
_MAX_SCAN = 32 * 1024 * 1024


class GlobParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pattern: str = Field(min_length=1, max_length=256)
    path: str = "."
    limit: int = Field(100, ge=1, le=500)


class GrepParams(GlobParams):
    glob: str = Field("**/*", min_length=1, max_length=256)
    ignore_case: bool = False


def _matches(pattern: str, name: str) -> bool:
    parts = pattern.split("/")
    names = name.split("/")
    if len(parts) == 1:
        return fnmatchcase(names[-1], pattern)

    @lru_cache(None)
    def visit(i: int, j: int) -> bool:
        if i == len(parts):
            return j == len(names)
        if parts[i] == "**":
            return visit(i + 1, j) or (j < len(names) and visit(i, j + 1))
        return j < len(names) and fnmatchcase(names[j], parts[i]) and visit(i + 1, j + 1)

    return visit(0, 0)


@lru_cache(maxsize=32)
def _index(workspace: Workspace, root: Path, generation: tuple):
    files, versions = [], []
    pending = [root]
    remaining = _MAX_ENTRIES
    limited = False
    while pending:
        directory = pending.pop()
        try:
            if directory.is_symlink() or directory.is_junction():
                continue
            resolved = workspace.resolve_path(directory.relative_to(workspace.root))
            if resolved != directory:
                continue
            versions.append((directory, directory.stat().st_mtime_ns))
            with os.scandir(directory) as it:
                for entry in islice(it, remaining + 1):
                    if not remaining:
                        limited = True
                        break
                    remaining -= 1
                    if entry.name in _SKIP or entry.is_symlink():
                        continue
                    path = Path(entry.path)
                    if path.is_junction() or not workspace.can_access(path.relative_to(workspace.root)):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif entry.is_file(follow_symlinks=False):
                        files.append(path)
        except OSError:
            continue
        if limited:
            break
    return sorted(files, key=lambda p: p.as_posix()), versions, limited


def _paths(workspace: Workspace, root: Path):
    stamp = (root.stat().st_mtime_ns,)
    files, versions, limited = _index(workspace, root, stamp)
    try:
        if all(d.stat().st_mtime_ns == ts for d, ts in versions):
            return files, limited
    except OSError:
        pass
    _index.cache_clear()
    files, _, limited = _index(workspace, root, stamp)
    return files, limited


class GlobTool(WorkspaceTool):
    name = "glob"
    description = "List workspace files by glob pattern, e.g. **/*.py. A bare filename pattern matches at any depth."
    max_retries = 2
    params_model = GlobParams
    input_schema = GlobParams.model_json_schema()

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = self.params_model.model_validate(params)
        return await asyncio.to_thread(self._search, p)

    def _search(self, p: GlobParams) -> ToolResult:
        grep = isinstance(p, GrepParams)
        pattern = (p.glob if grep else p.pattern).replace("\\", "/")
        if pattern.startswith("/") or ".." in pattern.split("/") or ":" in pattern or "\0" in pattern:
            return ToolResult("Expected a relative file pattern", True, "permission_denied")
        root = self.workspace.resolve_path(p.path)
        if not root.is_dir():
            return ToolResult("Expected a directory", True, "runtime_error")
        files, truncated = _paths(self.workspace, root)
        rows = []
        remaining = _MAX_SCAN
        query = p.pattern.casefold() if grep and p.ignore_case else p.pattern
        length = 0
        for file in files:
            if len(rows) >= p.limit or length >= 32768 or remaining <= 0:
                truncated = True
                break
            if not _matches(pattern, file.relative_to(root).as_posix()):
                continue
            name = file.relative_to(self.workspace.root).as_posix()
            try:
                if file.is_symlink() or file.is_junction() or self.workspace.resolve_path(name) != file:
                    continue
                if not file.is_file():
                    continue
                if not grep:
                    rows.append(name)
                    length += len(name)
                    continue
                with file.open("rb") as stream:
                    number = 0
                    while remaining > 0:
                        line = stream.readline(min(65536, remaining))
                        if not line or b"\0" in line:
                            break
                        remaining -= len(line)
                        number += 1
                        if not line.endswith(b"\n") and stream.peek(1):
                            # Keep the correct line numbers after a minified/oversized line.
                            truncated = True
                            while remaining and line and not line.endswith(b"\n"):
                                line = stream.readline(min(65536, remaining))
                                remaining -= len(line)
                            continue
                        text = line.decode("utf-8").rstrip("\r\n")
                        if query in (text.casefold() if p.ignore_case else text):
                            row = f"{name}:{number}:{text[:500]}"
                            rows.append(row)
                            length += len(row)
                            if len(rows) >= p.limit or length >= 32768:
                                truncated |= bool(stream.peek(1))
                                break
            except (OSError, UnicodeError, ValueError):
                continue
        if truncated or remaining <= 0:
            rows.append("[truncated]")
        return ToolResult("\n".join(rows) or "No matches.")


class GrepTool(GlobTool):
    name = "grep"
    description = "Find literal text by path, optional file glob and case folding. Returns path:line:text."
    params_model = GrepParams
    input_schema = GrepParams.model_json_schema()
