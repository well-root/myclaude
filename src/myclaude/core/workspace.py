"""Session-local paths and the project roots accepted by a daemon."""
from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path


_PROTECTED_NAMES = {
    ".ssh", ".aws", ".gnupg", ".kube", ".git", ".netrc", "_netrc", ".npmrc",
    ".pypirc", ".git-credentials", "credentials", "credentials.json", "secrets.json",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_ecdsa_sk", "id_ed25519_sk",
}
_KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".ppk", ".jks")


def is_sensitive_path(path: str | Path) -> bool:
    """Check components on both platforms, including a selected root's ancestors."""
    previous = ""
    for part in re.split(r"[/\\]+", str(path).casefold()):
        name = part.rstrip(" .")
        if not name:
            continue
        if name in _PROTECTED_NAMES or name.endswith(_KEY_SUFFIXES):
            return True
        if (name == ".env" or name.startswith(".env.")) and name != ".env.example":
            return True
        if previous == ".myclaude" and name in {"policy.toml", "policies", "memory"}:
            return True
        previous = name
    return False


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
        if (relative.anchor or ".." in relative.parts or ":" in str(path)
                or "\0" in str(path) or any(p.endswith((" ", ".")) for p in relative.parts)):
            raise PermissionError("expected a relative path inside the workspace")
        requested = self.root / relative
        if is_sensitive_path(requested):
            raise PermissionError("protected workspace path")
        target = requested.resolve()
        if not target.is_relative_to(self.root):
            raise PermissionError("path leaves the workspace")
        if is_sensitive_path(target):
            raise PermissionError("protected workspace path")
        try:
            info = target.stat()
        except FileNotFoundError:
            return target
        if not stat.S_ISDIR(info.st_mode) and (
            not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
        ):
            raise PermissionError("special files and hard links are not supported")
        return target

    def can_access(self, path: str | Path) -> bool:
        try:
            self.resolve_path(path)
        except (OSError, RuntimeError, ValueError):
            return False
        return True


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
