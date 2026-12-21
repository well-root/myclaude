"""Manage the signed-in OS user's files locally. No remote permissions API."""
from __future__ import annotations

from pathlib import Path

from myclaude.core.session import SessionStore
from myclaude.core.workspace import Workspace


def history_store() -> SessionStore:
    return SessionStore(Path.home() / ".myclaude" / "sessions")


def chats(workspace: Workspace):
    return history_store().list_chats(workspace)


def restore(workspace: Workspace, source: str, created: dict) -> None:
    if workspace != Workspace(Path(created["workspace_root"])):
        raise ValueError("Core selected a different workspace")
    history_store().restore_chat(workspace, source, created["session_id"])
