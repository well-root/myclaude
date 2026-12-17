"""User-owned permission files. Never take the storage location from a project."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import tomllib
from pathlib import Path

from myclaude.core.workspace import Workspace

_DEFAULT_POLICY_PATH = Path("~/.myclaude/policy.toml")


def _identity(workspace: Workspace) -> str:
    return os.path.normcase(str(workspace.root))


def project_policy_path(legacy_path: Path, workspace: Workspace) -> Path:
    key = hashlib.sha256(os.fsencode(_identity(workspace))).hexdigest()
    return legacy_path.expanduser().parent / "policies" / f"{key}.toml"


def _legacy_entries(table: dict, prefix: str = "") -> dict[str, str]:
    # The old writer emitted unquoted MCP tool names. TOML parses dots as tables.
    entries = {}
    for key, value in table.items():
        name = prefix + key
        if isinstance(value, dict):
            entries.update(_legacy_entries(value, name + "."))
        else:
            entries[name] = value
    return entries


def load_policy_file(
    path: Path | None = None, *, workspace: Workspace | None = None
) -> dict[str, str]:
    p = (path or _DEFAULT_POLICY_PATH).expanduser()
    try:
        with p.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    if workspace is not None and data.get("workspace") != _identity(workspace):
        raise ValueError("permission file does not match this workspace")
    always = data.get("always", {})
    if workspace is None and isinstance(always, dict):
        always = _legacy_entries(always)
    if not isinstance(always, dict) or any(v not in ("allow", "deny") for v in always.values()):
        raise ValueError("invalid [always] permission entries")
    return always


def _quoted(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def save_policy_file(
    always: dict[str, str], path: Path | None = None, *, workspace: Workspace | None = None
) -> None:
    p = (path or _DEFAULT_POLICY_PATH).expanduser()
    lines = []
    if workspace is not None:
        lines.append(f"workspace = {_quoted(_identity(workspace))}")
    lines.append("[always]")
    for tool, decision in sorted(always.items()):
        if decision not in ("allow", "deny"):
            raise ValueError("invalid permission decision")
        lines.append(f'{_quoted(tool)} = "{decision}"')

    p.parent.mkdir(parents=True, exist_ok=True)
    # Replace only after a complete write so interruption cannot truncate old denials.
    stream = tempfile.NamedTemporaryFile(
        dir=p.parent, prefix=".policy-", mode="w", encoding="utf-8", delete=False
    )
    temp = Path(stream.name)
    try:
        with stream:
            stream.write("\n".join(lines) + "\n")
        temp.replace(p)
    except OSError:
        temp.unlink(missing_ok=True)
        raise
