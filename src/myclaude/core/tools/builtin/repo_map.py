"""Bounded Python symbol extraction. No imports of project code."""
import ast
import asyncio
import heapq
import re

from pydantic import BaseModel, ConfigDict, Field

from myclaude.core.tools.base import ToolResult, WorkspaceTool
from myclaude.core.tools.builtin.search import _paths
from myclaude.core.tools.builtin.write_file import safe_preview


class MapParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = "."
    query: str = Field("", max_length=512)


def _symbols(body, prefix=""):
    for node in body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.lineno, prefix + node.name
            if isinstance(node, ast.ClassDef):
                yield from _symbols(node.body, prefix + node.name + ".")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, "import " + alias.name
        elif isinstance(node, ast.ImportFrom):
            yield node.lineno, "from " + "." * node.level + (node.module or "")


def project_map(workspace, path=".", query="", *, limit=12000):
    target = workspace.resolve_path(path)
    files, limited = _paths(workspace, target) if target.is_dir() else ([target], False)
    # Include identifiers embedded directly in Chinese questions.
    words = re.findall(r"\w{3,}|[^\x00-\x7f]{2,}", query.casefold()[:2000])
    words.extend(re.findall(r"[a-z_][a-z_0-9]{2,}", query.casefold()[:2000]))
    terms = set(words[:128])
    scores = []
    remaining = 4 * 1024 * 1024
    count = 0
    for file in files:
        if file.suffix != ".py":
            continue
        if count >= 400 or remaining <= 0 or len(scores) >= 10000:
            limited = True
            break
        count += 1
        name = file.relative_to(workspace.root)
        try:
            if workspace.resolve_path(name) != file:
                continue
            with file.open("rb") as stream:
                raw = stream.read(min(remaining, 262145))
            remaining -= len(raw)
            if len(raw) > 262144:
                limited = True
                continue
            tree = ast.parse(raw.decode("utf-8-sig"))
            for lineno, symbol in _symbols(tree.body):
                if len(scores) >= 10000:
                    limited = True
                    break
                label = f"{name.as_posix()}:{lineno} {symbol}"
                needle, candidate = symbol.casefold(), label.casefold()
                score = sum(3 if word in needle else 1 for word in terms if word in candidate)
                if score or not query:
                    scores.append((score, label[:400]))
        except (OSError, ValueError, SyntaxError, RecursionError, RuntimeError):
            continue
    rows = heapq.nlargest(200, scores, key=lambda x: x[0])
    text = safe_preview("\n".join(label for _,label in rows))
    if text and (limited or len(scores) > len(rows) or len(text) > limit):
        return text[:limit] + "\n[truncated]"
    return text


class RepoMapTool(WorkspaceTool):
    name = "repo_map"
    description = "Map Python definitions and imports under path, optionally ranked by query terms."
    params_model = MapParams
    input_schema = MapParams.model_json_schema()

    async def invoke(self, params):
        p = MapParams.model_validate(params)
        rows = await asyncio.to_thread(project_map, self.workspace, p.path, p.query)
        return ToolResult(rows or "No matching Python symbols")
