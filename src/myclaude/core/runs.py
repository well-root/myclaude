#run_id与runs的目录约定


from __future__ import annotations
#根据一些东西生成特定的数字 如时间戳等
import json
import re
import uuid
from collections.abc import Iterator
from datetime import datetime

from pathlib import Path

RUN_DIR=Path("runs")

#指定对应的路径
def run_dir(run_id:str) -> Path:
    return RUN_DIR / run_id
#指定run_id的事件日志路径
def events_file(run_id:str) -> Path:
    return run_dir(run_id) / "events.jsonl"

def event_file(run_id:str) -> Path:
    """内部统一events_file"""
    return events_file(run_id)

def read_run_events(run_id: str, *, session_id: str | None = None) -> Iterator[dict]:
    """Replay one run, including legacy logs that may contain other runs' rows."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        return
    sessions = Path("~/.myclaude/sessions").expanduser()
    if session_id is not None:
        path = sessions / session_id / "runs" / run_id / "events.jsonl"
    else:
        path = events_file(run_id)
        if not path.is_file():
            path = next(sessions.glob(f"*/runs/{run_id}/events.jsonl"), None)
    if path is None or not path.is_file():
        return

    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or row.get("run_id") != run_id:
                continue
            if session_id and row.get("session_id") not in (None, "", session_id):
                continue
            kind = row.get("type")
            if not isinstance(kind, str) or kind.startswith("permission."):
                continue
            yield row


#生成唯一的run id
def new_run_id() -> str:
    ts=datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix=uuid.uuid4().hex[:6]
    return f"{ts}-{suffix}"

#创建 含父级的目录并且返回
def ensure_run_dir(run_id:str) -> Path:
    path = run_dir(run_id)
    path.mkdir(parents=True, exist_ok=True)
    return path





