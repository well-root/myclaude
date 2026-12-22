from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from myclaude.core.storage import atomic_json
from myclaude.core.task.model import Task, TaskStatus


def _now() -> str:
    return datetime.now(UTC).isoformat()


def task_files(directory: Path) -> list[Path]:
    if directory.is_symlink() or directory.is_junction():
        raise ValueError("Linked task directory")
    files = []
    for path in directory.glob("task_*.json"):
        if not path.stem[5:].isascii() or not path.stem[5:].isdigit():
            continue
        if (path.is_symlink() or path.is_junction() or not path.is_file()
                or path.stat().st_nlink != 1):
            raise ValueError("Expected a regular, unlinked task file")
        files.append(path)
    return sorted(files, key=lambda p: int(p.stem[5:]))


class TaskManager:
    """One file per task. Compute effective blockers from a consistent read."""

    def __init__(self, tasks_dir: Path) -> None:
        self._dir = tasks_dir
        self._dir.mkdir(parents=True, exist_ok=True)

    def task_files(self) -> list[Path]:
        return task_files(self._dir)

    def max_id(self) -> int:
        return max((int(f.stem[5:]) for f in self.task_files()), default=0)

    def _snapshot(self) -> dict[int, Task]:
        tasks = {}
        for path in self.task_files():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                task = Task.from_dict(data)
                if path.name == f"task_{task.id}.json":
                    tasks[task.id] = task
            except (ValueError, KeyError, TypeError):
                # Invalid files still reserve their numeric IDs.
                continue
        done = {t.id for t in tasks.values() if t.status == "completed"}
        for task in tasks.values():
            task.blocked_by = sorted(set(task.blocked_by) - done)
        return tasks

    def load(self, task_id: int) -> Task:
        task = self._snapshot().get(task_id)
        if task is None:
            raise ValueError(f"task {task_id} not found")
        return task

    def save(self, task: Task) -> None:
        atomic_json(self._dir / f"task_{task.id}.json", task.to_dict())

    @staticmethod
    def _validate(task: Task, tasks: dict[int, Task]) -> None:
        seen = set()
        pending = list(task.blocked_by)
        while pending:
            dep = pending.pop()
            if dep == task.id:
                if dep in task.blocked_by:
                    raise ValueError("a task cannot block itself")
                raise ValueError("task dependency cycle")
            if dep not in tasks:
                raise ValueError(f"blocked_by task {dep} not found")
            if dep not in seen:
                seen.add(dep)
                pending.extend(tasks[dep].blocked_by)
        task.blocked_by = sorted({i for i in task.blocked_by if tasks[i].status != "completed"})
        if task.blocked_by and task.status != "pending":
            raise ValueError("Complete blocking tasks before starting or finishing this task")

    def create(self, subject: str, description: str = "",
               blocked_by: list[int] | None = None) -> Task:
        tasks = self._snapshot()
        now = _now()
        task = Task(self.max_id() + 1, subject, description, "pending",
                    list(blocked_by or []), now, now)
        self._validate(task, tasks)
        self.save(task)
        return task

    def get(self, task_id: int) -> Task:
        return self.load(task_id)

    def update(self, task_id: int, *, status: TaskStatus | None = None,
               add_blocked_by: list[int] | None = None,
               remove_blocked_by: list[int] | None = None) -> Task:
        tasks = self._snapshot()
        if task_id not in tasks:
            raise ValueError(f"task {task_id} not found")
        task = tasks[task_id]
        if status is not None:
            if status not in ("pending", "in_progress", "completed"):
                raise ValueError(f"invalid status: {status!r}")
            if task.status == "completed" and status != "completed":
                raise ValueError("Completed tasks cannot be reopened")
            task.status = status
        add, remove = set(add_blocked_by or []), set(remove_blocked_by or [])
        if add & remove:
            raise ValueError("Cannot add and remove the same dependency")
        task.blocked_by = sorted((set(task.blocked_by) | add) - remove)
        self._validate(task, tasks)
        task.updated_at = _now()
        self.save(task)
        return task

    def list_all(self) -> list[Task]:
        return list(self._snapshot().values())

    # 格式化任务列表摘要，供 task_list 工具返回给 Agent
    def format_list(self) -> str:
        tasks = self.list_all()
        if not tasks:
            return "No tasks."
        marker = {
            "pending": "[ ]",
            "in_progress": "[>]",
            "completed": "[x]",
        }
        lines: list[str] = []
        for t in tasks:
            blocked = (
                f" (blocked by: {t.blocked_by})"
                if t.blocked_by
                else ""
            )
            lines.append(
                f"{marker.get(t.status, '[?]')} "
                f"#{t.id}: {t.subject}{blocked}"
            )
        return "\n".join(lines)

