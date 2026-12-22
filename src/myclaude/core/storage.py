"""Atomic file replacement shared by session and task storage."""
import json
from pathlib import Path
import tempfile
from typing import Any


def atomic_json(path: Path, data: dict[str, Any]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2)
    Path(tmp.name).replace(path)
