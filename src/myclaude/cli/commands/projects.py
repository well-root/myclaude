"""Manage the signed-in OS user's files locally. No remote permissions API."""
from __future__ import annotations

from pathlib import Path

from myclaude.core.permissions import PermissionManager
from myclaude.core.session import SessionStore
from myclaude.core.workspace import Workspace


def history_store() -> SessionStore:
    return SessionStore(Path.home() / ".myclaude" / "sessions")


def chats(workspace: Workspace):
    return history_store().list_chats(workspace)


def format_usage(stats: dict) -> str:
    budget = stats["budget"]
    lines = []
    for label, counter, limit in (
        ("Turn", stats["turn"], budget["max_tokens_per_run"]),
        ("Session", stats["usage"], budget["max_tokens_per_session"]),
    ):
        cap = f" / {limit}" if limit else ""
        lines.append(f"{label}: {counter['tokens']}{cap} tokens "
                     f"({counter['input_tokens']} in, {counter['output_tokens']} out, "
                     f"{counter['calls']} calls)")
    if budget["input_per_million"] and budget["output_per_million"]:
        limit = budget["max_cost_per_session"]
        cap = f" / {limit:g}" if limit else ""
        lines.append(f"Estimated session cost: {stats['usage']['cost']:.6f}{cap}")
    else:
        lines.append("Estimated session cost unavailable (rates not configured)")
    return "\n".join(lines)


def restore(workspace: Workspace, source: str, created: dict) -> None:
    if workspace != Workspace(Path(created["workspace_root"])):
        raise ValueError("Core selected a different workspace")
    history_store().restore_chat(workspace, source, created["session_id"])


def permissions(workspace: Workspace, action: str = "list", tool: str | None = None) -> str:
    manager = PermissionManager(policy_file=Path.home() / ".myclaude" / "policy.toml")
    if action != "list":
        if not tool:
            raise ValueError("Expected tool name")
        manager.update_policy(workspace, tool, action)
    elif tool:
        raise ValueError("Use permissions list without a tool name")
    rows = manager.list_policy(workspace)
    return "\n".join([str(workspace.root), *(f"{k}  {v}" for k,v in sorted(rows.items()))]
                     + ([] if rows else ["No saved decisions"]))
