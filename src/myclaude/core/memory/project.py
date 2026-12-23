"""Explicit user notes keyed by the canonical workspace, outside the repository."""
import hashlib
import json
import os
from pathlib import Path

from myclaude.core.storage import atomic_json
from myclaude.core.trace.privacy import redact
from myclaude.core.workspace import Workspace


def memory(workspace: Workspace, content: str = "/memory") -> str:
    identity = os.path.normcase(str(workspace.root))
    key = hashlib.sha256(os.fsencode(identity)).hexdigest()
    path = Path.home() / ".myclaude" / "memory" / f"{key}.json"
    for entry in (path.parent.parent, path.parent, path):
        if entry.is_symlink() or entry.is_junction():
            raise ValueError("Linked memory location")
    items = []
    if path.exists():
        if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 65536:
            raise ValueError("Invalid project memory")
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or data.get("workspace") != identity:
            raise ValueError("Invalid memory identity")
        items = data.get("notes")
        if not isinstance(items, list) or any(not isinstance(s, str) for s in items):
            raise ValueError("Invalid project notes")
    cmd, *rest = content.split(maxsplit=1)
    arg = rest[0].strip() if rest else ""
    if cmd == "/memory" and not arg:
        return redact("\n".join(f"{n}. {item}" for n,item in enumerate(items, 1)))[:8192]
    if cmd == "/remember":
        if not arg or not arg.isprintable() or redact(arg) != arg or len(arg) > 500:
            raise ValueError("Expected a short single-line note without credentials")
        if len(items) >= 32 or sum(map(len, items)) + len(arg) > 7500:
            raise ValueError("Memory full. Use /forget ID first")
        items.append(arg)
    elif cmd == "/forget" and arg.isdecimal() and 1 <= int(arg) <= len(items):
        items.pop(int(arg)-1)
    else:
        raise ValueError("Use /memory, /remember TEXT or /forget ID")
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, {"workspace": identity, "notes": items})
    return f"Updated project memory ({len(items)} notes)"
