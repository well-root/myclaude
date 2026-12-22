"""Local Git tools scoped to a workspace. No free-form flags or remote operations."""
from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from myclaude.core.tools.base import PreparedAction, ReviewedTool, ToolResult, WorkspaceTool
from myclaude.core.tools.builtin.write_file import safe_preview
from myclaude.core.workspace import Workspace


class StatusParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class DiffParams(StatusParams):
    paths: list[str] = Field(default_factory=list, max_length=64)
    staged: bool = False


class CommitParams(StatusParams):
    paths: list[str] = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=500)


class Repository:
    def __init__(self, workspace: Workspace):
        self.workspace = workspace
        self.root = workspace.root

    async def git(self, *args: str) -> bytes:
        binary = shutil.which("git")
        if not binary:
            raise RuntimeError("Git is unavailable")
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP", "LANG",
        }}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="")
        proc = await asyncio.create_subprocess_exec(
            binary, "--no-pager", "--literal-pathspecs", "-c", "core.fsmonitor=false",
            "-c", "color.ui=false", *args, cwd=self.root, env=env,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        data = bytearray()
        try:
            async with asyncio.timeout(25):
                while chunk := await proc.stdout.read(32768):
                    if len(data) + len(chunk) > 2 * 1024 * 1024:
                        raise ValueError("Git output too large. Select fewer files.")
                    data.extend(chunk)
                if await proc.wait():
                    raise RuntimeError(f"Git {args[0]} failed. Check repository state and local configuration.")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
        return bytes(data)

    async def check(self):
        top = await self.git("rev-parse", "--show-toplevel")
        if Path(top.decode().rstrip("\r\n")).resolve() != self.root:
            raise PermissionError("Use the repository root as the workspace")

    def literal(self, name: str) -> Path:
        if (not name or name == "." or any(c in name for c in "*?[]\\:")
                or not name.isprintable() or Path(name).as_posix() != name):
            raise PermissionError("Expected literal workspace file names using forward slashes")
        path = self.workspace.resolve_path(name)
        if self.root / name != path or path.is_symlink() or path.is_dir():
            raise PermissionError("Only regular workspace files are allowed")
        return path

    def visible(self, name: str) -> bool:
        try:
            self.literal(name)
            return True
        except (ValueError, OSError, RuntimeError):
            return False

    async def diff(self, paths: list[str], staged: bool = False) -> bytes:
        if not paths:
            return b""
        return await self.git("diff", "--cached" if staged else "HEAD", "--no-renames",
                              "--no-ext-diff", "--no-textconv", "--ignore-submodules=all",
                              "--", *paths)

    async def review(self, paths: list[str]):
        await self.check()
        # Hooks can change the selection or have unrelated side effects.
        hooks = self.root / (await self.git("rev-parse", "--git-path", "hooks")).decode().strip()
        if any((hooks / name).is_file() for name in (
            "pre-commit", "prepare-commit-msg", "commit-msg", "post-commit",
            "post-index-change", "reference-transaction",
        )):
            raise PermissionError("Repository has commit hooks. Review and commit manually.")
        head = await self.git("rev-parse", "--verify", "HEAD")
        branch = await self.git("symbolic-ref", "--short", "HEAD")
        tracked = await self.git("ls-tree", "-z", "HEAD", "--", *paths)
        names = {row.split(b"\t", 1)[1].decode() for row in tracked.split(b"\0")
                 if row.startswith((b"100644 ", b"100755 "))}
        if names != set(paths) or len(names) != len(paths):
            raise PermissionError("Select distinct regular files already tracked in HEAD")
        fingerprints = []
        for name in paths:
            path = self.literal(name)
            if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
                raise PermissionError("Missing or oversized Git file")
            with path.open("rb") as stream:
                fingerprints.append(hashlib.file_digest(stream, "sha256").digest())
        patch = await self.diff(paths)
        if not patch or len(patch) > 32768 or b"Binary files " in patch:
            raise ValueError("Select a non-empty, reviewable text diff of at most 32 KiB")
        return head, branch, fingerprints, patch


class GitStatusTool(WorkspaceTool):
    name = "git_status"
    description = "Show local repository status. Protected files are omitted."
    params_model = StatusParams
    input_schema = StatusParams.model_json_schema()

    async def invoke(self, params):
        repo = Repository(self.workspace)
        await repo.check()
        data = await repo.git("status", "--porcelain=v1", "-z", "--no-renames",
                              "--ignore-submodules=all", "--untracked-files=all")
        rows = [row for row in data.decode(errors="replace").split("\0")
                if row and repo.visible(row[3:])]
        return ToolResult(safe_preview("\n".join(rows)[:32768]) or "No visible changes.")


class GitDiffTool(WorkspaceTool):
    name = "git_diff"
    description = "Inspect changes to tracked files vs HEAD. Set staged=true to show the index only."
    params_model = DiffParams
    input_schema = DiffParams.model_json_schema()

    async def invoke(self, params):
        request = DiffParams.model_validate(params)
        repo = Repository(self.workspace)
        await repo.check()
        for name in request.paths:
            repo.literal(name)
        # Even a literal pathspec can expand to a directory in the index.
        # Filter the actual changed names and match requested files exactly.
        data = await repo.git("diff", "--cached" if request.staged else "HEAD", "--name-only",
                              "--no-renames", "--no-ext-diff", "--no-textconv", "-z",
                              "--", *request.paths)
        selected = set(request.paths)
        paths = [p for p in data.decode().split("\0")
                 if p and (not selected or p in selected) and repo.visible(p)]
        if len(paths) > 64:
            return ToolResult("Too many changes. Select up to 64 paths.", True, "validation_error")
        diff = await repo.diff(paths, request.staged)
        text = safe_preview(diff[:32768].decode(errors="replace"))
        if len(diff) > 32768:
            text += "\n[truncated]"
        return ToolResult(text or "No visible changes.")


class GitCommitTool(ReviewedTool):
    name = "git_commit"
    description = ("Request one-time approval to commit the full working versions of explicitly "
                   "named tracked files only. Other staged changes stay staged. No push.")
    require_explicit_approval = True
    params_model = CommitParams
    input_schema = CommitParams.model_json_schema()

    async def prepare(self, params):
        request = CommitParams.model_validate(params)
        if not request.message.strip() or not request.message.isprintable():
            raise ValueError("Provide a non-empty, single-line commit message")
        repo = Repository(self.workspace)
        for name in request.paths:
            repo.literal(name)
        state = await repo.review(request.paths)
        head, branch, _, patch = state
        preview = safe_preview(
            f"Local commit on {branch.decode().strip()} @ {head[:10].decode()} (one approval only)\n"
            f"Message: {request.message}\nFull files: {request.paths!r}\n{patch.decode()}"
        )

        async def execute():
            try:
                if await repo.review(request.paths) != state:
                    return ToolResult("Commit inputs changed. Request fresh approval.", True, "conflict")
            except (ValueError, OSError, RuntimeError):
                return ToolResult("Cannot revalidate commit. Request fresh approval.", True, "conflict")
            await repo.git("commit", "--only", "-m", request.message, "--", *request.paths)
            return ToolResult("Local commit created for " + ", ".join(request.paths))

        return PreparedAction(preview, execute)
