"""Session-local paths and the project roots accepted by a daemon."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Workspace:
    root: Path = field(default_factory=Path.cwd)

    def __post_init__(self) -> None:
        path = Path(self.root)
        if not path.is_absolute():
            raise ValueError("workspace_root must be an absolute path")
        root = path.resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError("workspace_root must be a directory")
        object.__setattr__(self, "root", root)

    def resolve_path(self, path: str | Path) -> Path:
        """Resolve existing links, including links above files yet to be created."""
        relative = Path(path)
        if relative.anchor or ".." in relative.parts:
            raise PermissionError("expected a relative path inside the workspace")
        target = (self.root / relative).resolve()
        if not target.is_relative_to(self.root):
            raise PermissionError("path leaves the workspace")
        return target


class WorkspaceRoots:
    """Capture allowed roots once. An RPC can select, but never add, a root."""

    def __init__(self) -> None:
        self.default = Workspace()
        extra = os.environ.get("MYCLAUDE_WORKSPACE_ROOTS", "").split(os.pathsep)
        self.allowed = (self.default.root, *(Workspace(Path(p)).root for p in extra if p))

    def select(self, requested: str | None) -> Workspace:
        if requested is None:
            return self.default
        path = Path(requested)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("workspace_root must be an absolute project directory")
        if any(path.is_relative_to(base) for base in self.allowed):
            workspace = Workspace(path)
            if any(workspace.root.is_relative_to(base) for base in self.allowed):
                return workspace
        raise PermissionError("workspace_root is outside the daemon's allowed roots")
