from __future__ import annotations
import json
import tempfile
import re
import shutil

from myclaude.core.task.manager import task_files
from myclaude.core.workspace import Workspace
import logging
from datetime import UTC,datetime
from pathlib import Path
from typing import Any

from myclaude.core.compact.budget import (
    TOOL_RESULT_KEEP,
    TOOL_RESULT_LIMIT,
    truncate_tool_results,
)
from myclaude.core.config import CompactionConfig
from myclaude.core.session.model import Session

logger = logging.getLogger(__name__)
MessageContent=str|list[dict[str, Any]]

def _now()->str:
    return datetime.now(UTC).isoformat()

def atomic_json(path: Path, data: dict[str, Any]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2)
    Path(tmp.name).replace(path)


class SessionStore:
    #初始化文件来存储根目录；截断阈值可由 [compaction] 配置覆盖
    def __init__(
        self,
        root:Path,
        *,
        tool_result_limit:int=TOOL_RESULT_LIMIT,
        tool_result_keep:int=TOOL_RESULT_KEEP,
    )->None:
        self.root=root.expanduser()
        self.root.mkdir(exist_ok=True,parents=True)
        self.tool_result_limit=tool_result_limit
        self.tool_result_keep=tool_result_keep

    #指定返回的路径
    def session_dir(self,sid:str)->Path:
        return self.root /sid

    def runs_dir(self,sid:str)->Path:
        return self.session_dir(sid)/"runs"

    def read_meta(self, sid: str) -> Session:
        data = json.loads(
            (self.session_dir(sid) / "meta.json").read_text(encoding="utf-8")
        )
        return Session.from_dict(data)

    #追加api消息
    def append_message(
            self,
            sid:str,
            role:str,
            content:MessageContent,
            run_id:str|None=None,
    )->None:
        row:dict[str,Any]={"ts":_now(),"role":role,"content":content}
        if run_id is not None:
            row["run_id"]=run_id
        path=self.session_dir(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        with (path / "thread.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
#增加
    def append_messages(
            self,
            sid: str,
            messages: list[dict[str, Any]],
            run_id: str,
    ) -> None:
        for msg in messages:
            self.append_message(
                sid,
                role=str(msg["role"]),
                content=msg["content"],
                run_id=run_id,
            )

    def read_messages(
        self, sid: str, *, compaction: CompactionConfig | None = None, offset: int = 0
    ) -> list[dict[str, Any]]:
        path = self.session_dir(sid) / "thread.jsonl"
        if not path.exists():
            return []

        messages: list[dict[str, Any]] = []
        with path.open("rb") as stream:
            stream.seek(offset)
            for line_no, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line.decode("utf-8"))
                    if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
                        raise ValueError
                    body = row.get("content")
                    if not isinstance(body, str) and not (
                        isinstance(body, list) and all(isinstance(b, dict) for b in body)
                    ):
                        raise ValueError
                except ValueError:
                    logger.warning("skip broken thread row sid=%s line=%s", sid, line_no)
                    continue
                messages.append({"role": row["role"], "content": body})

        # 先保证 tool_use / tool_result 配对合法，再做长度截断
        messages = self._trim_orphan_tool_use(messages)
        return truncate_tool_results(
            messages,
            limit=compaction.tool_result_limit if compaction else self.tool_result_limit,
            keep=compaction.tool_result_keep if compaction else self.tool_result_keep,
        )
    #写入操作
    def write_meta(self,session:Session)->None:
        path=self.session_dir(session.id)
        path.mkdir(parents=True, exist_ok=True)
        atomic_json(path / "meta.json", session.to_dict())

    # 裁掉尾部未配对 tool_use 以及其后的消息，避免 Anthropic messages.invalid
    def _trim_orphan_tool_use(
            self, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        pending: set[str] = set()
        last_balanced = 0
        for idx, msg in enumerate(messages, start=1):
            content = msg.get("content")
            if isinstance(content, list):
                if msg.get("role") == "assistant":
                    for block in content:
                        if block.get("type") == "tool_use":
                            pending.add(str(block.get("id", "")))
                elif msg.get("role") == "user":
                    for block in content:
                        if block.get("type") == "tool_result":
                            pending.discard(
                                str(block.get("tool_use_id", ""))
                            )
            if not pending:
                last_balanced = idx
        if pending:
            logger.warning("trim orphan tool_use blocks from thread")
            return messages[:last_balanced]
        return messages

    def save_summary(self, sid: str, text: str) -> None:
        directory = self.session_dir(sid)
        offset = (directory / "thread.jsonl").stat().st_size
        atomic_json(directory / "summary.json", {"text": text, "offset": offset})

    def read_context(self, sid: str, *, compaction: CompactionConfig | None = None):
        directory = self.session_dir(sid)
        try:
            record = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
            offset, text = record["offset"], record["text"]
            if not isinstance(text, str) or not text.strip() or type(offset) is not int:
                raise ValueError
            with (directory / "thread.jsonl").open("rb") as stream:
                if not 0 < offset <= stream.seek(0, 2):
                    raise ValueError
                stream.seek(offset - 1)
                if stream.read(1) != b"\n":
                    raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            return self.read_messages(sid, compaction=compaction)
        return [
            {"role":"user", "content": text},
            {"role":"assistant", "content":"Understood, I'll continue from this summary."},
            *self.read_messages(sid, compaction=compaction, offset=offset),
        ]

    # 读取 notes.md 全文，文件不存在时返回空字符串
    def read_notes(self, sid: str) -> str:
        path = self.session_dir(sid) / "notes.md"
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    # 将一条主动笔记追加到 notes.md
    def append_note(self, sid: str, content: str, run_id: str) -> None:
        path = self.session_dir(sid)
        path.mkdir(parents=True, exist_ok=True)
        with (path / "notes.md").open("a", encoding="utf-8") as f:
            f.write(f"## Note ({_now()}, {run_id})\n{content}\n\n")


    def _chat(self, workspace: Workspace, sid: str) -> Session:
        if not re.fullmatch(r"sess-[0-9a-f]{12}", sid):
            raise ValueError("Invalid session ID")
        directory = self.session_dir(sid)
        try:
            if directory.is_symlink() or directory.is_junction():
                raise ValueError("Linked session directory")
            for name in ("meta.json", "thread.jsonl", "summary.json", "notes.md"):
                item = directory / name
                if item.is_symlink() or item.is_junction() or (
                    item.exists() and (not item.is_file() or item.stat().st_nlink != 1)
                ):
                    raise ValueError("Expected a regular, unlinked session file")
            data = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
            if data.get("id") != sid or not data.get("workspace_root"):
                raise ValueError("Missing verified project")
            session = Session.from_dict(data)
            if session.workspace != workspace or session.mode != "chat":
                raise ValueError("Session not available in this project")
            return session
        except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Session not available in this project") from exc

    def list_chats(self, workspace: Workspace) -> list[Session]:
        result = []
        for directory in self.root.glob("sess-*"):
            try:
                session = self._chat(workspace, directory.name)
            except ValueError:
                continue
            if (directory / "thread.jsonl").is_file():
                result.append(session)
        return sorted(result, key=lambda s: s.updated_at, reverse=True)

    def rename_chat(self, workspace: Workspace, sid: str, title: str) -> None:
        session = self._chat(workspace, sid)
        if session.status != "closed" or not 1 <= len(title.strip()) <= 120:
            raise ValueError("Expected a closed chat and 1 to 120 characters")
        session.title = title.strip()
        self.write_meta(session)

    def restore_chat(self, workspace: Workspace, source: str, target: str) -> None:
        """Fork local history into a fresh chat, without copying run or approval ownership."""
        old = self._chat(workspace, source)
        new = self._chat(workspace, target)
        if old.id == new.id or new.status != "active" or new.run_ids:
            raise ValueError("Expected a fresh session")
        src, dst = self.session_dir(source), self.session_dir(target)
        names = ("thread.jsonl", "summary.json", "notes.md")
        if not (src / "thread.jsonl").is_file() or any((dst / name).exists() for name in names):
            raise ValueError("Missing history or nonempty destination")
        tasks = src / ".tasks"
        dest = dst / ".tasks"
        if dest.exists() or dest.is_symlink() or dest.is_junction():
            raise ValueError("Destination already has tasks")
        files = task_files(tasks)
        if files:
            dest.mkdir()
            names += tuple(f".tasks/{f.name}" for f in files)
        for name in names:
            if (src / name).is_file():
                with (src / name).open("rb") as reader, (dst / name).open("xb") as writer:
                    shutil.copyfileobj(reader, writer)
