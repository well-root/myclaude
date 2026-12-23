"""In-memory undo log. Commits and restores run without yielding on the Core loop."""
from __future__ import annotations

import asyncio
import os
import stat
import tempfile
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from myclaude.core.config import WorkflowConfig


@dataclass
class Change:
    before: bytes | None
    after: bytes

    @property
    def size(self):
        return len(self.before or b"") + len(self.after)


@dataclass
class Point:
    number: int
    run: str
    files: dict[Path, Change] = field(default_factory=dict)
    size: int = 0


MAX_BYTES = 32 * 1024 ** 2


@dataclass
class Journal:
    points: list[Point] = field(default_factory=list)
    active: set[asyncio.Task] = field(default_factory=set)
    counter: int = 0
    confirmation: tuple | None = None

    def start(self, run: str) -> Point:
        self.counter += 1
        point = Point(self.counter, run)
        self.points.append(point)
        return point

    def commit(self, run: str, path: Path, change: Change, replace: Callable) -> None:
        last = self.points[-1] if self.points else None
        prior = last.files.get(path) if last and last.run == run else None
        if prior:
            if prior.after != change.before:
                raise ValueError("File changed outside this turn")
            change.before = prior.before
        delta = change.size - (prior.size if prior else 0)
        if delta + (last.size if last and last.run == run else 0) > MAX_BYTES:
            raise ValueError("Turn checkpoint full")
        replace()
        if not last or last.run not in ("", run):
            last = self.start(run)
        last.run = run
        last.files[path] = change
        last.size += delta
        self.confirmation = None
        # Keep the current turn. Older whole checkpoints expire together.
        size = 0
        for index in range(len(self.points)-1, -1, -1):
            size += self.points[index].size
            if index < len(self.points)-1 and (size > MAX_BYTES or len(self.points)-index > 64):
                del self.points[:index+1]
                break

    async def control(self, workspace, command: str) -> str:
        from myclaude.core.tools.builtin.write_file import _read, safe_preview
        cmd, *args = command.split()
        if cmd == "/checkpoint" and not args:
            p = self.points[-1] if self.points and not self.points[-1].files else self.start("")
            return f"Checkpoint {p.number}"
        if cmd == "/checkpoints" and not args:
            return safe_preview("\n".join(
                f"{p.number}  {p.run}  "+", ".join(str(f.relative_to(workspace.root)) for f in p.files)
                for p in self.points)) or "No checkpoints"
        if cmd not in {"/undo", "/restore", "/diff"}:
            raise ValueError("Unknown command")
        delete = cmd == "/restore" and len(args) == 2 and args[-1] == "--delete-new"
        if delete:
            args.pop()
        if len(args)>1 or (cmd == "/restore" and not args) or (cmd == "/undo" and args):
            raise ValueError("Use /undo, /diff [ID] or /restore ID")
        number = int(args[0]) if args else next((p.number for p in reversed(self.points) if p.files), None)
        index = next((i for i,p in enumerate(self.points) if p.number == number), None)
        if index is None:
            raise ValueError("Checkpoint not found")
        batch = {}
        for point in self.points[index:]:
            for path, item in point.files.items():
                earlier = batch.get(path)
                if earlier and earlier.after != item.before:
                    raise ValueError("Conflict between checkpoints")
                batch[path] = Change(earlier.before if earlier else item.before, item.after)
        if not batch:
            return "No changes"
        if cmd == "/diff":
            return await asyncio.to_thread(preview, workspace, batch)

        def validate(path, change):
            if workspace.resolve_path(path.relative_to(workspace.root)) != path or _read(path) != change.after:
                raise ValueError(f"Conflict: {path.name} changed")
        for path, item in batch.items():
            validate(path, item)
        new = tuple(path for path, item in batch.items() if item.before is None)
        if new and not delete:
            self.confirmation = (number, new)
            names = ", ".join(repr(str(p.relative_to(workspace.root))) for p in new)
            return f"Would delete {names}. Confirm with /restore {number} --delete-new"
        if delete and self.confirmation != (number, new):
            raise ValueError("Preview the restore first")
        self.confirmation = None
        for path, item in batch.items():
            if item.before is None:
                continue
            with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as tmp:
                tmp.write(item.before)
                tmp.close()
                validate(path, item)
                os.chmod(tmp.name, stat.S_IMODE(path.stat().st_mode))
                os.replace(tmp.name, path)
        for path in new:
            validate(path, batch[path])
            path.unlink()
        del self.points[index:]
        return f"Restored checkpoint {number} ({len(batch)} files)"


def preview(workspace, files) -> str:
    from myclaude.core.tools.builtin.write_file import _diff
    text = ""
    for path, item in files.items():
        text += _diff(path.relative_to(workspace.root).as_posix(), item.before, item.after) + "\n"
        if len(text) > 24000:
            return text[:24000] + "\n[truncated]"
    return text


@dataclass
class Turn:
    journal: Journal
    run: str
    files: dict[Path, Change] = field(default_factory=dict)

    settings: WorkflowConfig = field(default_factory=WorkflowConfig)
    owners: dict[Path, str] = field(default_factory=dict)
    conflicts: set[str] = field(default_factory=set)
    hook_failed: bool = False
    pending: set[asyncio.Task] = field(default_factory=set)

    def track(self, task: asyncio.Task):
        self.pending.add(task)
        self.journal.active.add(task)
        task.add_done_callback(self.pending.discard)
        task.add_done_callback(self.journal.active.discard)

    async def wait_for_workers(self):
        # Children can start their own background tasks before they exit.
        while active := [task for task in self.pending if not task.done()]:
            await asyncio.wait(active)

    def commit(self, path, before, after, replace):
        actor = current_actor.get() or self.run
        if self.owners.get(path, actor) != actor:
            self.conflicts.add(actor)
            raise ValueError("File conflict: another agent already changed this file")
        change = Change(before, after)
        self.journal.commit(self.run, path, change, replace)
        self.files[path] = change
        self.owners[path] = actor


current_actor: ContextVar[str] = ContextVar("current_actor", default="")
current_turn: ContextVar[Turn | None] = ContextVar("current_turn", default=None)
