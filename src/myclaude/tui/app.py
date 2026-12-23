# tui/app.py 展示画面（Ai）
from __future__ import annotations
import logging
import asyncio
from myclaude.core.session.commands import CONTROL_COMMANDS, message_method
import json
import time
from typing import Any

from rich.markdown import Markdown as RichMarkdown
from rich.markup import escape
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Label, Static, TextArea

from myclaude.core.runs import read_run_events
from myclaude.core.skills.loader import SkillLoader
from myclaude.core.workspace import Workspace
from myclaude.cli.commands.projects import chats, format_usage, permissions, restore, history_store
from myclaude.core.transport.socket_client import (
    IpcError,
    SocketClient,
)

log=logging.getLogger(__name__)
def _preview(s: str, n: int) -> str:
    return s[:n] + "…" if len(s) > n else s


def _params_str(params: dict[str, Any]) -> str:
    return json.dumps(params, ensure_ascii=False)

# 从工具参数中提取最适合摘要展示的关键字段
def _param_summary(
    tool_name: str,
    params: dict[str, Any],
    max_len: int = 72,
) -> str:
    keys_by_tool = {
        "read_file": ("path",),
        "write_file": ("path",),
        "list_dir": ("path", "max_depth"),
        "bash": ("command",),
        "note_save": ("content",),
    }
    keys = keys_by_tool.get(tool_name, ())
    parts = [
        f"{key}={params[key]!r}"
        for key in keys
        if key in params
    ]
    if not parts:
        parts = [
            f"{key}={value!r}"
            for key, value in list(params.items())[:2]
        ]
    return _preview(", ".join(parts), max_len)

class PermissionSelect(Static):
    """内联权限选择控件：挂载在日志流外，键盘焦点无需 ModalScreen。"""

    can_focus = True

    DEFAULT_CSS = """
    PermissionSelect {
        height: auto;
        padding: 0 2;
        margin-bottom: 1;
    }
    """

    _CHOICES: tuple[tuple[str, str, str], ...] = (
        ("allow_once",   "Allow once",   "y / 1"),
        ("always_allow", "Always allow in project", "a / 2"),
        ("deny_once",    "Deny",         "n / 3"),
        ("always_deny",  "Always deny in project",  "d / 4"),
    )
    _KEY_MAP: dict[str, str] = {
        "y": "allow_once",  "1": "allow_once",
        "a": "always_allow", "2": "always_allow",
        "n": "deny_once",   "3": "deny_once",
        "d": "always_deny", "4": "always_deny",
    }

    # 用户作出权限决策时发布，携带工具 ID 和决策字符串
    class Decided(Message):
        def __init__(
                self,
                widget: "PermissionSelect",
                tool_use_id: str,
                decision: str,
        ) -> None:
            self.widget = widget
            self.tool_use_id = tool_use_id
            self.decision = decision
            super().__init__()

    # 初始化控件，存储工具 ID（用于 IPC 回复）
    def __init__(self, tool_use_id: str, *, allow_permanent: bool = True) -> None:
        super().__init__("")
        self._choices = tuple(c for c in self._CHOICES if allow_permanent or c[0] != "always_allow")
        self._key_map = {k: v for k, v in self._KEY_MAP.items() if allow_permanent or v != "always_allow"}
        self._tool_use_id = tool_use_id
        self._cursor = 0

    def on_mount(self) -> None:
        self.update(self._render_ui())
        self.focus()
        log.debug(
            "PermissionSelect.on_mount  can_focus=%s  focused_after=%r",
            self.can_focus,
            self.app.focused,
        )

    # 生成带光标高亮的选项列表文本
    def _render_ui(self) -> str:
        lines: list[str] = []
        for i, (_, label, key_hint) in enumerate(self._choices):
            if i == self._cursor:
                lines.append(
                    f"  [bold cyan]❯ {label}[/bold cyan]  "
                    f"[dim]{key_hint}[/dim]"
                )
            else:
                lines.append(
                    f"    {label}  [dim]{key_hint}[/dim]"
                )
        lines.append("[dim]  ↑↓ navigate   enter confirm[/dim]")
        return "\n".join(lines)

    # 方向键导航；快捷键直接选择；enter 确认光标位置
    def on_key(self, event: events.Key) -> None:
        log.debug(
            "PermissionSelect.on_key  key=%r  char=%r",
            event.key, event.character,
        )
        key = event.key
        if key in ("up", "k"):
            event.stop()
            self._cursor = (
                self._cursor - 1
            ) % len(self._choices)
            self.update(self._render_ui())
        elif key in ("down", "j"):
            event.stop()
            self._cursor = (
                self._cursor + 1
            ) % len(self._choices)
            self.update(self._render_ui())
        elif key == "enter":
            event.stop()
            self._pick(self._choices[self._cursor][0])
        else:
            decision = self._key_map.get(key)
            if decision is not None:
                event.stop()
                self._pick(decision)

    # 发布决策消息，由宿主 App 负责 IPC 回复和控件清理
    def _pick(self, decision: str) -> None:
        log.debug("PermissionSelect._pick  decision=%s", decision)
        self.post_message(
            self.Decided(self, self._tool_use_id, decision)
        )


class PermissionBlock(Static):
    """日志里的权限审批摘要。"""

    _LABEL_MAP: dict[str, str] = {
        "allow_once":   "allowed (once)",
        "always_allow": "always allowed in project",
        "deny_once":    "denied",
        "always_deny":  "always denied in project",
        "timeout":      "⏱ timed out",
    }
    LABEL_MAP = _LABEL_MAP

    # 子类提交消息：用户作出权限决策时发布
    class Resolved(Message):
        def __init__(
                self,
                block: "PermissionBlock",
                decision: str,
        ) -> None:
            self.block = block
            self.decision = decision
            super().__init__()

    # 初始化审批块，记录工具 ID、名称和参数预览
    def __init__(
            self,
            tool_use_id: str,
            tool_name: str,
            param_preview: str,
    ) -> None:
        self._tool_use_id = tool_use_id
        self._tool_name = tool_name
        self._param_preview = param_preview
        self._resolved = False
        super().__init__(
            self._pending_text(), classes="log-line"
        )

    def _pending_text(self) -> str:
        preview = (
            f"  [dim]{escape(self._param_preview)}[/dim]"
            if self._param_preview else ""
        )
        return (
            f"[bold red]? permission[/bold red]  "
            f"[bold]{self._tool_name}[/bold]{preview}"
        )

    # 将块收缩为单行摘要并发布 Resolved 消息
    def _resolve(self, decision: str) -> None:
        if self._resolved:
            return
        self._resolved = True
        self._param_preview = self._param_preview.partition("\n")[0]
        allowed = decision in ("allow_once", "always_allow")
        icon = (
            "[bold green]✓[/bold green]"
            if allowed
            else "[bold red]✗[/bold red]"
        )
        label = self._LABEL_MAP.get(decision, decision)
        preview = (
            f"  [dim]{escape(self._param_preview)}[/dim]"
            if self._param_preview else ""
        )
        self.update(
            f"{icon} permission  "
            f"[bold]{self._tool_name}[/bold]{preview}  "
            f"[dim]{label}[/dim]"
        )
        self.post_message(self.Resolved(self, decision))




class LLMStreamBlock(Static):
    """在同一个 Static widget 中累积 LLM 流式 token。"""

    DEFAULT_CSS = """
    LLMStreamBlock {
        height: auto;
        padding: 0 2;
        color: $text;
    }
    """

    def __init__(self) -> None:
        super().__init__("")
        self._text = ""
        self._finalized = False

    # 追加一个 token 并刷新显示
    def append_token(self, token: str) -> None:
        self._text += token
        self.update(self._text)

    # 流结束时把纯文本换成 Rich Markdown 渲染
    def finalize_markdown(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        if self._text.strip():
            self.update(
                RichMarkdown(
                    self._text, code_theme="monokai"
                )
            )


class ToolCallBlock(Widget):
    """可折叠的工具调用块：折叠时显示摘要，点击展开细节。"""

    DEFAULT_CSS = """
    ToolCallBlock {
        height: auto;
        padding: 0 0;
    }
    ToolCallBlock > .detail {
        display: none;
        padding: 0 4;
        color: $text-muted;
    }
    ToolCallBlock.expanded > .detail {
        display: block;
    }
    """

    def __init__(
        self, tool_name: str, params: dict[str, Any]
    ) -> None:
        super().__init__()
        self._tool_name = tool_name
        self._params = params
        self._params_full = _params_str(params)
        self._output = ""
        self._elapsed_ms = 0
        self._is_error = False
        self._finished = False

    def compose(self) -> ComposeResult:
        yield Static(
            self._summary(), classes="summary"
        )
        yield Static("", classes="detail")

    # 生成摘要行文本
    def _summary(self) -> str:
        # note_save 成功时不展示具体内容，避免聊天区噪声
        if (
                self._tool_name == "note_save"
                and self._finished
                and not self._is_error
        ):
            return (
                f"  [green]remembered[/green]  "
                f"[dim]{self._elapsed_ms}ms[/dim]"
            )

        params_pre = escape(
            _preview(self._params_full, 60)
        )
        name = escape(self._tool_name)
        icon = "[bold yellow]✎[/bold yellow]"
        line = (
            f"  {icon} [bold]{name}[/bold]  "
            f"[dim]{params_pre}[/dim]"
        )
        if self._finished:
            out_pre = escape(_preview(self._output, 50))
            color = "red" if self._is_error else "dim"
            hint = (
                "  [dim]▸ click to expand[/dim]"
                if len(self._output) > 50
                else ""
            )
            line += (
                f"\n  [dim]↳[/dim] "
                f"[{color}]{out_pre}[/{color}]"
                f"  [dim]{self._elapsed_ms}ms[/dim]{hint}"
            )
        return line

    # 工具调用完成时更新结果并刷新摘要
    def set_result(
        self,
        output: str,
        elapsed_ms: int,
        *,
        is_error: bool = False,
    ) -> None:
        self._output = output
        self._elapsed_ms = elapsed_ms
        self._is_error = is_error
        self._finished = True
        if self.children:
            self.query_one(
                ".summary", Static
            ).update(self._summary())

    # 点击时切换展开/折叠
    def on_click(self) -> None:
        if not self._finished:
            return
        if "expanded" in self.classes:
            self.remove_class("expanded")
        else:
            detail = self.query_one(".detail", Static)
            detail.update(
                f"[dim]params:[/dim]\n"
                f"    {escape(self._params_full)}\n"
                f"[dim]output:[/dim]\n"
                f"    {escape(self._output)}\n"
                f"[dim]elapsed:[/dim] "
                f"{self._elapsed_ms}ms"
            )
            self.add_class("expanded")

class SlashCompleteWidget(Static):
    """斜杠命令自动补全弹出框：输入 / 时显示可用 skill 列表。"""

    can_focus = False

    DEFAULT_CSS = """
    SlashCompleteWidget {
        height: auto;
        padding: 0 1;
        margin: 0 2;
        background: $surface;
        border: round $surface-lighten-2;
    }
    """

    # 用户选中某条命令时发布
    class Selected(Message):
        def __init__(self, skill_name: str) -> None:
            self.skill_name = skill_name
            super().__init__()

    def __init__(self, items: list[tuple[str, str]]) -> None:
        super().__init__("")
        self._all_items = items
        self._filtered: list[tuple[str, str]] = list(items)
        self._cursor = 0

    # 根据查询字符串筛选列表，重置光标并重新渲染
    def set_query(self, query: str) -> None:
        q = query.lower()
        self._filtered = [
            (n, d) for n, d in self._all_items if not q or q in n.lower()
        ]
        self._cursor = min(self._cursor, max(0, len(self._filtered) - 1))
        if self.is_attached:
            self._redraw()

    def move_up(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor - 1) % len(self._filtered)
            self._redraw()

    def move_down(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor + 1) % len(self._filtered)
            self._redraw()

    def select_current(self) -> None:
        if self._filtered:
            self.post_message(self.Selected(self._filtered[self._cursor][0]))

    def has_selection(self) -> bool:
        return len(self._filtered) > 0

    def on_mount(self) -> None:
        self._redraw()

    # 渲染筛选后的命令列表，高亮当前光标项
    def _redraw(self) -> None:
        if not self._filtered:
            self.update("[dim]  no matching commands[/dim]")
            return
        lines: list[str] = []
        for i, (name, desc) in enumerate(self._filtered):
            desc_part = f"  [dim]{escape(desc)}[/dim]" if desc else ""
            if i == self._cursor:
                lines.append(
                    f"  [bold cyan]❯ /{escape(name)}[/bold cyan]{desc_part}"
                )
            else:
                lines.append(
                    f"    [cyan]/{escape(name)}[/cyan]{desc_part}"
                )
        lines.append(
            "[dim]  ↑↓ navigate   tab/enter select   esc dismiss[/dim]"
        )
        self.update("\n".join(lines))


class ChatTextArea(TextArea):
    """Enter 提交；Shift/Alt/Ctrl+J/Cmd+Enter 换行。"""

    DEFAULT_CSS = """
    ChatTextArea {
        height: auto;
        min-height: 3;
        max-height: 12;
        border: round $surface-lighten-2;
        background: $background;
        padding: 0 1;
        margin: 1 2;
        scrollbar-size-vertical: 1;
    }
    ChatTextArea:focus {
        border: round $accent;
        background: $background;
    }
    """

    # 子类自定义提交消息，供宿主 App 监听
    class Submitted(Message):
        def __init__(self, area: ChatTextArea) -> None:
            self.text_area = area
            self.value = area.text
            super().__init__()

    # 输入内容以 / 开头且无空格时发布，query 为 / 之后的字符串；None 表示收起弹窗
    class SlashChanged(Message):
        def __init__(self, query: str | None) -> None:
            self.query = query
            super().__init__()

    # 文本变化时检测 / 前缀，通知宿主 App 更新自动补全弹窗
    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        text = self.text
        if text.startswith("/") and " " not in text:
            self.post_message(ChatTextArea.SlashChanged(query=text[1:]))
        else:
            self.post_message(ChatTextArea.SlashChanged(query=None))

    # Enter 提交；↑↓/Tab/Esc 路由到自动补全弹窗；组合键插入换行
    async def _on_key(self, event: events.Key) -> None:
        key = event.key

        popup: SlashCompleteWidget | None = None
        try:
            popup = self.app.query_one(SlashCompleteWidget)
        except NoMatches:
            popup = None

        if key == "enter":
            event.stop()
            event.prevent_default()
            if popup is not None and popup.has_selection():
                popup.select_current()
                return
            if self.text.strip():
                self.post_message(self.Submitted(self))
            return
        if key in (
            "alt+enter",
            "shift+enter",
            "ctrl+j",
            "super+enter",
        ):
            event.stop()
            event.prevent_default()
            if not self.read_only:
                self.insert("\n")
            return
        if popup is not None:
            if key == "up":
                event.stop()
                event.prevent_default()
                popup.move_up()
                return
            elif key == "down":
                event.stop()
                event.prevent_default()
                popup.move_down()
                return
            elif key == "tab":
                event.stop()
                event.prevent_default()
                popup.select_current()
                return
            elif key == "escape":
                event.stop()
                event.prevent_default()
                self.post_message(ChatTextArea.SlashChanged(query=None))
                return
        await super()._on_key(event)


class MyClaudeTuiApp(App[None]):
    """myclaude TUI：终端滚屏风格，实时展示 agent 执行过程。"""

    TITLE = "myclaude"
    BINDINGS = [
        Binding("ctrl+q", "quit", "quit"),
        Binding("ctrl+x", "stop", "stop run", priority=True),
    ]
    CSS = """
    Screen { background: $background; }
    #header {
        height: 1;
        background: $primary;
        color: $text;
        padding: 0 1;
    }
   #log-view { height: 1fr; }
    Static.user-turn { color: cyan; padding: 1 2 0 2; }
    Static.run-header { color: cyan; padding: 1 2 0 2; }
    Static.step-divider { color: $text-muted; padding: 0 2; }
    Static.run-ok { color: green; padding: 0 2 1 2; }
    Static.run-err { color: red; padding: 0 2 1 2; }
    Static.usage { padding: 0 2; }
    Static.log-line { padding: 0 2; }
    """

    def __init__(
        self,
        host: str,
        port: int,
        replay_run_id: str | None = None,
        resume_id: str | None = None,
    ) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._replay_run_id = replay_run_id
        self._resume_id = resume_id
        self._workspace = Workspace()
        self._client: SocketClient | None = None
        self._current_llm: LLMStreamBlock | None = None
        self._pending_tool_blocks: dict[
            str, ToolCallBlock
        ] = {}
        self._pending_permission_blocks: dict[str,PermissionBlock]={}
        self._session_id: str | None = None
        self._busy = False
        # 最近一次 llm.user 报告的上下文水位（0~1）
        self._last_context_pct: float = 0.0
        self._slash_items: list[tuple[str, str]] = []
        self._subagent_run_ids: dict[str, str] = {}  # child run_id -> description
        self._subagent_start_times: dict[str, float] = {}
        self._subagent_llm_blocks: dict[str, LLMStreamBlock] = {}

    def compose(self) -> ComposeResult:
        yield Label(
            "[bold]myclaude[/bold]  "
            "[dim]connecting...[/dim]",
            id="header",
        )
        yield VerticalScroll(id="log-view")
        yield ChatTextArea(
            id="prompt", show_line_numbers=False
        )

    def on_mount(self) -> None:
        self._slash_items = self._build_slash_items()
        self.run_worker(
            self._socket_loop(),
            exclusive=True,
            name="socket",
        )
        prompt = self._prompt()
        if prompt is not None:
            prompt.disabled = True
            prompt.border_title = "connecting..."

    # 构建斜杠命令候选列表：内建命令 + 所有已注册 skill
    def _build_slash_items(self) -> list[tuple[str, str]]:
        items: list[tuple[str, str]] = [
            ("compact", "compress context window"), ("stop", "stop this run (Ctrl+X)"),
            ("sessions", "list local chats"), ("resume", "continue a chat by ID"),
            ("permissions", "list, allow, deny or revoke a tool"), ("usage", "show usage and limits"),
        ]
        try:
            loader = SkillLoader(self._workspace)
            for skill in loader.list_all_skills():
                desc = skill.description.splitlines()[0] if skill.description else ""
                if len(desc) > 60:
                    desc = desc[:57] + "..."
                items.append((skill.name, desc))
        except Exception:
            pass
        return items

    # 根据 / 前缀查询字符串挂载、更新或移除自动补全弹窗
    def on_chat_text_area_slash_changed(
        self, event: ChatTextArea.SlashChanged
    ) -> None:
        query = event.query
        if query is None:
            try:
                self.query_one(SlashCompleteWidget).remove()
            except NoMatches:
                pass
            return
        try:
            popup = self.query_one(SlashCompleteWidget)
            popup.set_query(query)
        except NoMatches:
            popup = SlashCompleteWidget(self._slash_items)
            self.mount(popup, before="#prompt")
            popup.set_query(query)

    # 用户选中自动补全项后将 /{name} 填入输入框并移除弹窗
    def on_slash_complete_widget_selected(
        self, event: SlashCompleteWidget.Selected
    ) -> None:
        prompt = self._prompt()
        if prompt is not None:
            prompt.text = f"/{event.skill_name} "
            prompt.move_cursor(prompt.document.end)
        try:
            self.query_one(SlashCompleteWidget).remove()
        except NoMatches:
            pass

    def on_key(self, event: events.Key) -> None:
        log.debug(
            "App.on_key  key=%r  focused=%r",
            event.key, self.focused,
        )
        if not self._pending_permission_blocks:
            return
        try:
            select = self.query_one(PermissionSelect)
            if select.has_focus:
                return  # PermissionSelect 有焦点时自行处理
            key = event.key
            decision = select._key_map.get(key)
            if decision:
                event.stop()
                select._pick(decision)
            elif key in ("up", "k"):
                event.stop()
                select._cursor = (select._cursor - 1) % len(select._choices)
                select.update(select._render_ui())
            elif key in ("down", "j"):
                event.stop()
                select._cursor = (select._cursor + 1) % len(select._choices)
                select.update(select._render_ui())
            elif key == "enter":
                event.stop()
                select._pick(
                    select._choices[
                        select._cursor
                    ][0]
                )
        except Exception:
            pass

    # 退出前尽力关闭当前 session，失败也不阻塞退出
    async def action_quit(self) -> None:
        if (
                self._client is not None
                and self._session_id is not None
        ):
            try:
                await self._client.send_command(
                    "session.close",
                    {"session_id": self._session_id},
                )
            except (IpcError, RuntimeError, OSError):
                self._append(
                    Static(
                        "[yellow]warning: failed to close "
                        "session[/yellow]"
                    )
                )
        self.exit()

    async def action_stop(self) -> None:
        if not self._client or not self._session_id:
            return
        try:
            result = await self._client.send_command("run.cancel", {"session_id": self._session_id})
            if result["cancelled"]:
                for block in self._pending_permission_blocks.values():
                    block._resolve("deny_once")
                self._pending_permission_blocks.clear()
                for select in self.query(PermissionSelect):
                    select.remove()
            else:
                self._append(Static("No active run", classes="log-line"))
        except (IpcError, OSError) as exc:
            self._append(Static(escape(str(exc)), classes="log-line"))

    def _show_history(self, sid: str) -> None:
        messages = history_store().read_messages(sid)
        for message in messages[-30:]:
            body = message["content"]
            if isinstance(body, list):
                body = " ".join(b.get("text", "") for b in body if b.get("type") == "text")
            if body:
                self._append(Static(f"{message['role']}> {body}", markup=False, classes="log-line"))

    async def _local_command(self, content: str) -> None:
        cmd, *args = content.split()
        try:
            if cmd == "/stop":
                await self.action_stop()
                return
            if cmd == "/permissions":
                if len(args) > 2:
                    raise ValueError("Use /permissions [list|allow|deny|revoke] [tool]")
                result = permissions(self._workspace, *args)
            elif cmd == "/sessions":
                result = "\n".join(f"{s.id}  {s.updated_at}  {s.title!r}" for s in chats(self._workspace))
            elif not self._session_id or not self._client or self._busy:
                result = "Wait for this run to finish"
            elif cmd in CONTROL_COMMANDS:
                reply = await self._client.send_command("session.control", {
                    "session_id": self._session_id, "content": content,
                })
                result = reply["text"]
            elif cmd == "/usage":
                stats = await self._client.send_command("session.usage", {"session_id":self._session_id})
                result = format_usage(stats)
            else:
                rows = chats(self._workspace)
                sid = args[0] if args else next((s.id for s in rows if s.id != self._session_id), None)
                if not sid or sid == self._session_id or not any(s.id == sid for s in rows):
                    raise ValueError("Choose another chat in this project with /sessions")
                self._resume_id = sid
                await self._client.send_command("session.close", {"session_id":self._session_id})
                await self._client.close()
                return
            self._append(Static(result or "No matching sessions", markup=False, classes="log-line"))
        except (OSError, ValueError, IpcError) as exc:
            self._append(Static(str(exc), markup=False, classes="log-line"))

    # 输入框提交：发送 session.send_message
    async def on_chat_text_area_submitted(
            self, event: ChatTextArea.Submitted
    ) -> None:
        content = event.value.strip()
        if not content:
            return
        if content.split()[0] in CONTROL_COMMANDS | {"/sessions", "/resume", "/permissions", "/usage", "/stop"}:
            event.text_area.text = ""
            await self._local_command(content)
            return
        # /compact [focus]：手动压缩当前 session，focus 传给摘要 prompt
        if content.split(maxsplit=1)[0] == "/compact":
            event.text_area.text = ""
            focus = content[len("/compact"):].strip()
            if (
                    self._client is not None
                    and self._session_id is not None
                    and not self._busy
            ):
                self.run_worker(
                    self._do_compact(focus),
                    name="compact",
                    exclusive=False,
                )
            else:
                self._append(
                    Static(
                        "[yellow]agent busy or disconnected"
                        "[/yellow]",
                        classes="log-line",
                    )
                )
            return
        if (
                self._client is None
                or self._session_id is None
                or self._busy
        ):
            self._append(
                Static(
                    "[yellow]agent busy or disconnected"
                    "[/yellow]",
                    classes="log-line",
                )
            )
            return

        self._busy = True
        prompt = event.text_area
        prompt.text = ""
        prompt.disabled = True
        prompt.border_title = "agent is working..."
        self._append(
            Static(
                f"[bold]>[/bold] {escape(content)}",
                classes="user-turn",
            )
        )
        self._update_header("running")
        # 在 worker 中执行 IPC 发送，使 App 消息泵在 agent 运行期间仍能处理键盘/焦点等消息
        self.run_worker(
            self._do_send_message(content),
            exclusive=False,
            name="send_message",
        )

    async def _do_send_message(self, content: str) -> None:
        if self._client is None:
            return
        try:
            await self._client.send_command(
                message_method(content),
                {
                    "session_id": self._session_id,
                    "content": content,
                },
            )
        except (IpcError, RuntimeError, OSError) as e:
            self._busy = False
            prompt = self._prompt()
            if prompt is not None:
                prompt.disabled = False
                prompt.border_title = (
                    "type a message — enter to send"
                )
            self._update_header("ready")
            self._append(
                Static(
                    f"[red]send error: {escape(str(e))}"
                    "[/red]",
                    classes="log-line",
                )
            )

    # 在 worker 中执行手动压缩命令，完成后显示结果横幅
    async def _do_compact(self, focus: str = "") -> None:
        if self._client is None or self._session_id is None:
            return
        self._busy = True
        prompt = self._prompt()
        if prompt is not None:
            prompt.disabled = True
            prompt.border_title = "compacting context..."
        self._update_header("compacting")
        self._append(
            Static(
                "[dim]⚡ compacting context...[/dim]",
                classes="log-line",
            )
        )
        try:
            result = await self._client.send_command(
                "session.compact",
                {"session_id": self._session_id, "focus": focus},
            )
            summary_tokens = int(result.get("summary_tokens", 0))
            saved_tokens = int(result.get("saved_tokens", 0))
            self._last_context_pct = 0.0
            self._append(
                Static(
                    f"[bold cyan]⚡ Context compacted[/bold cyan]"
                    f"  [dim]summary={summary_tokens} tokens"
                    f"  saved≈{saved_tokens} tokens[/dim]",
                    classes="log-line",
                )
            )
        except (IpcError, RuntimeError, OSError) as e:
            self._append(
                Static(
                    f"[red]compact error: {escape(str(e))}[/red]",
                    classes="log-line",
                )
            )
        finally:
            self._busy = False
            prompt = self._prompt()
            if prompt is not None:
                prompt.disabled = False
                prompt.border_title = (
                    "type a message — enter to send, "
                    "shift+enter for newline"
                )
                prompt.focus()
            self._update_header("ready")

        # 处理内联审批控件的用户决策：发送 IPC 响应并恢复输入框

    async def on_permission_select_decided(
            self, msg: PermissionSelect.Decided
    ) -> None:
        tool_use_id = msg.tool_use_id
        decision = msg.decision
        log.info(
            "permission decided tool_use_id=%s decision=%s",
            tool_use_id, decision,
        )
        try:
            await msg.widget.remove()
            perm_block = self._pending_permission_blocks.pop(
                tool_use_id, None
            )
            if perm_block is not None:
                perm_block._resolve(decision)
            if self._client is not None:
                try:
                    await self._client.send_command(
                        "permission.respond",
                        {
                            "tool_use_id": tool_use_id,
                            "decision": decision,
                        },
                    )
                except (IpcError, RuntimeError, OSError):
                    pass
            if not self._pending_permission_blocks:
                p = self._prompt()
                if p is not None:
                    p.disabled = False
                    p.border_title = (
                        "type a message — enter to send"
                    )
                    p.focus()
        except Exception:
            log.exception(
                "on_permission_select_decided failed "
                "tool_use_id=%s",
                tool_use_id,
            )

    # 向日志视图追加一个 widget 并滚动到底部
    def _append(self, widget: Widget) -> None:
        log_view = self.query_one(
            "#log-view", VerticalScroll
        )
        log_view.mount(widget)
        log_view.scroll_end(animate=False)

    # 结束当前 LLM 流式块（下一个 token 会开启新块）
    def _break_llm(self) -> None:
        if self._current_llm is not None:
            self._current_llm.finalize_markdown()
        self._current_llm = None

    # 在输入框正上方内联挂载权限选择控件
    def _mount_permission_select(self, select: PermissionSelect) -> None:
        prompt = self._prompt()
        if prompt is not None:
            self.mount(select, before=prompt)
        else:
            self.mount(select)

    # 安全获取输入框，组件测试未挂载时返回 None
    def _prompt(self) -> ChatTextArea | None:
        try:
            return self.query_one(
                "#prompt", ChatTextArea
            )
        except NoMatches:
            return None

    # 生成 context 占用率的彩色进度条字符串；pct 超界时夹到 0~1
    def _render_ctx_bar(self, pct: float) -> str:
        pct = max(0.0, min(1.0, pct))
        filled = int(pct * 20)
        bar = "█" * filled + "░" * (20 - filled)
        label = f"ctx:{pct * 100:.1f}%"
        if pct >= 0.85:
            color = "bold red"
        elif pct >= 0.70:
            color = "yellow"
        else:
            color = "dim"
        return f"[{color}]{label} {bar}[/{color}]"

    # 根据连接和运行状态刷新顶部标题
    def _update_header(self, state: str) -> None:
        try:
            header = self.query_one("#header", Label)
        except NoMatches:
            return
        session = (
            f"  [dim]{self._session_id}[/dim]"
            if self._session_id
            else ""
        )
        color = {
            "ready": "green",
            "running": "yellow",
            "disconnected": "red",
            "connecting": "dim",
        }.get(state, "dim")
        header.update(
            f"[bold]myclaude[/bold]  "
            f"[dim]{self._host}:{self._port}[/dim]"
            f"{session}  [{color}]{state}[/{color}]"
        )

    # 管理 SocketClient 生命周期：连接、订阅、建会话、断线重连
    async def _socket_loop(self) -> None:
        while True:
            client = SocketClient(self._host, self._port)
            self._client = None
            try:
                await client.connect()
            except (ConnectionRefusedError, OSError):
                self._update_header("disconnected")
                await asyncio.sleep(2)
                continue

            self._client = client
            self._update_header("connecting")
            loop_task = asyncio.create_task(
                client.run_event_loop()
            )

            async def on_event(
                    event: dict[str, Any],
            ) -> None:
                try:
                    self._handle_event(event)
                except Exception as exc:
                    # 单个事件渲染失败不终止 socket 循环
                    self._append(
                        Static(
                            "[red]event handler error: "
                            f"{escape(str(exc))}[/red]",
                            classes="log-line",
                        )
                    )

            client.on_event(on_event)

            try:
                if self._replay_run_id is not None:
                    for event in read_run_events(self._replay_run_id):
                        await on_event(event)
                    self._replay_run_id = None
                created = await client.send_workspace_command(
                    "session.create", {"mode": "chat"}, self._workspace
                )
                self._session_id = str(created["session_id"])
                if self._resume_id:
                    sid, self._resume_id = self._resume_id, None
                    try:
                        restore(self._workspace, sid, created)
                        self._show_history(self._session_id)
                    except (ValueError, OSError) as exc:
                        self._append(Static(f"Cannot resume: {exc}", markup=False, classes="log-line"))
                params: dict[str, Any] = {
                    "topic": [
                        "session.*",
                        "run.*",
                        "step.*",
                        "tool.*",
                        "llm.token",
                        "llm.user",
                        "log.*",
                        "permission.*",
                        "context.*",
                        "subagent.*",
                        "skill.*",
                    ],
                    "scope": f"session:{self._session_id}",
                }
                await client.send_command(
                    "event.subscribe", params
                )
                prompt = self._prompt()
                if prompt is not None:
                    prompt.disabled = False
                    prompt.border_title = (
                        "type a message — enter to send, "
                        "shift+enter for newline"
                    )
                    prompt.focus()
                self._update_header("ready")
                await loop_task
            except IpcError as e:
                self._update_header("disconnected")
                self._append(
                    Static(
                        "[red]subscribe error: "
                        f"{escape(str(e))}[/red]",
                        classes="log-line",
                    )
                )
            finally:
                if not loop_task.done():
                    loop_task.cancel()
                    try:
                        await loop_task
                    except asyncio.CancelledError:
                        pass
                self._client = None
                self._session_id = None
                self._busy = False
                prompt = self._prompt()
                if prompt is not None:
                    prompt.disabled = True
                    prompt.border_title = (
                        "disconnected, retrying..."
                    )
                self._break_llm()
                await client.close()

            self._update_header("disconnected")
            await asyncio.sleep(2)

    # 根据事件 type 路由到对应渲染逻辑
    def _handle_event(self, event: dict[str, Any]) -> None:
        t = event.get("type", "")
        run_id = str(event.get("run_id", ""))

        if t == "llm.token":
            token = str(event.get("token", ""))
            if run_id in self._subagent_run_ids:
                # 子 agent 的 token 进入独立的缩进块，不污染父 agent 的流
                block = self._subagent_llm_blocks.get(run_id)
                if block is None:
                    block = LLMStreamBlock()
                    block.styles.padding = (0, 2, 0, 6)
                    self._append(block)
                    self._subagent_llm_blocks[run_id] = block
                block.append_token(token)
                return
            if self._current_llm is None:
                llm_block = LLMStreamBlock()
                self._append(llm_block)
                self._current_llm = llm_block
            self._current_llm.append_token(token)
            return

        self._break_llm()

        if t == "session.waiting_for_input":
            self._busy = False
            prompt = self._prompt()
            if prompt is not None:
                prompt.disabled = False
                prompt.border_title = (
                    "type a message — enter to send, "
                    "shift+enter for newline"
                )
                prompt.focus()
            self._update_header("ready")

        elif t == "session.closed":
            self._busy = False
            prompt = self._prompt()
            if prompt is not None:
                prompt.disabled = True
                prompt.border_title = "session closed"
            self._update_header("disconnected")

        elif t == "run.started":
            run_id = escape(str(event.get("run_id", "")))
            goal = escape(str(event.get("goal", "")))
            self._append(
                Static(
                    f"[bold cyan]▶ run[/bold cyan]  "
                    f"[dim]{run_id}[/dim]\n"
                    f"  [dim]goal:[/dim] {goal}",
                    classes="run-header",
                )
            )

        elif t == "skill.invoked":
            skill_name = str(event.get("skill_name", ""))
            arguments = str(event.get("arguments", ""))
            args_preview = _preview(arguments, 80) if arguments else ""
            args_part = (
                f"  [dim]{escape(args_preview)}[/dim]"
                if args_preview
                else ""
            )
            self._append(
                Static(
                    f"[bold cyan]/{escape(skill_name)}[/bold cyan]{args_part}",
                    classes="log-line",
                )
            )

        elif t == "subagent.started":
            description = str(event.get("description", ""))
            self._subagent_run_ids[run_id] = description
            self._subagent_start_times[run_id] = time.monotonic()
            short_id = run_id[:8] if len(run_id) >= 8 else run_id
            self._append(
                Static(
                    f"[dim]┌─[/dim] [cyan]{escape(_preview(description, 72))}[/cyan]"
                    f"  [dim]{escape(short_id)}[/dim]",
                    classes="log-line",
                )
            )

        elif t == "subagent.finished":
            status = str(event.get("status", ""))
            description = self._subagent_run_ids.pop(
                run_id, str(event.get("description", ""))
            )
            start = self._subagent_start_times.pop(run_id, None)
            block = self._subagent_llm_blocks.pop(run_id, None)
            if block is not None:
                block.finalize_markdown()
            elapsed = (
                f"  [dim]{time.monotonic() - start:.1f}s[/dim]"
                if start is not None
                else ""
            )
            desc_part = (
                f"[cyan]{escape(_preview(description, 72))}[/cyan]{elapsed}"
            )
            if status == "success":
                self._append(
                    Static(
                        f"[dim]└─[/dim] [bold green]✓[/bold green] {desc_part}",
                        classes="log-line",
                    )
                )
            else:
                self._append(
                    Static(
                        f"[dim]└─[/dim] [bold red]✗[/bold red] {desc_part}",
                        classes="log-line",
                    )
                )

        elif t == "step.started":
            if run_id in self._subagent_run_ids:
                return
            step = event.get("step", "")
            self._append(
                Static(
                    f"[dim]── step {step} "
                    f"{'─' * 48}[/dim]",
                    classes="step-divider",
                )
            )

        elif t == "step.finished":
            if run_id in self._subagent_run_ids:
                block = self._subagent_llm_blocks.pop(run_id, None)
                if block is not None:
                    block.finalize_markdown()
                return
            step = event.get("step", "")
            self._append(
                Static(
                    f"[dim]  step {step} done[/dim]",
                    classes="step-divider",
                )
            )

        elif t == "tool.call_started":
            tool_use_id = str(
                event.get("tool_use_id", "")
            )
            tool_name = str(event.get("tool_name", ""))
            params = event.get("params") or {}
            if not isinstance(params, dict):
                params = {"value": params}
            block = ToolCallBlock(tool_name, params)
            if run_id in self._subagent_run_ids:
                block.styles.padding = (0, 2, 0, 6)
            self._pending_tool_blocks[tool_use_id] = block
            self._append(block)

        elif t == "tool.call_finished":
            tool_use_id = str(
                event.get("tool_use_id", "")
            )
            elapsed_ms = int(
                event.get("elapsed_ms") or 0
            )
            output = str(event.get("output") or "")
            block = self._pending_tool_blocks.pop(
                tool_use_id, None
            )
            if block is not None:
                block.set_result(output, elapsed_ms)

        elif t == "tool.call_failed":
            tool_use_id = str(
                event.get("tool_use_id", "")
            )
            elapsed_ms = int(
                event.get("elapsed_ms") or 0
            )
            error_msg = str(
                event.get("error_msg") or ""
            )
            block = self._pending_tool_blocks.pop(
                tool_use_id, None
            )
            if block is not None:
                block.set_result(
                    error_msg,
                    elapsed_ms,
                    is_error=True,
                )

        elif t == "run.finished":
            status = event.get("status", "")
            steps = event.get("steps", 0)
            reason = str(event.get("reason") or "")
            if status == "success":
                self._append(
                    Static(
                        "[bold green]✓ completed"
                        "[/bold green]  "
                        f"[dim]{steps} steps[/dim]",
                        classes="run-ok",
                    )
                )
            else:
                detail = (
                    f"  [dim]{escape(reason)}[/dim]"
                    if reason
                    else ""
                )
                self._append(
                    Static(
                        "[bold red]✗ failed[/bold red]"
                        f"{detail}  "
                        f"[dim]{steps} steps[/dim]",
                        classes="run-err",
                    )
                )

        elif t == "llm.user":
            if run_id in self._subagent_run_ids:
                return
            cache_read = event.get(
                "cache_read_input_tokens", 0
            )
            cache_write = event.get(
                "cache_read_output_tokens", 0
            )
            try:
                pct = float(event.get("context_pct") or 0.0)
            except (TypeError, ValueError):
                pct = 0.0
            self._last_context_pct = pct
            ctx_bar = self._render_ctx_bar(pct)
            self._append(
                Static(
                    f"[dim]  tokens  "
                    f"in={event.get('input_tokens')} "
                    f"out={event.get('output_tokens')} "
                    f"cache_read={cache_read} "
                    f"cache_write={cache_write}[/dim]"
                    f"  {ctx_bar}",
                    classes="usage",
                )
            )

        elif t == "context.compacted":
            orig = int(event.get("original_tokens") or 0)
            summary = int(event.get("summary_tokens") or 0)
            self._last_context_pct = 0.0
            self._append(
                Static(
                    f"[bold cyan]⚡ Context compacted[/bold cyan]"
                    f"  [dim]original≈{orig} tokens"
                    f" → summary={summary} tokens[/dim]",
                    classes="log-line",
                )
            )

        elif t == "log.line":
            level = str(event.get("level", "INFO"))
            color = (
                "bold red"
                if level == "ERROR"
                else (
                    "yellow"
                    if level == "WARNING"
                    else "dim"
                )
            )
            source = escape(
                str(event.get("source", ""))
            )
            message = escape(
                str(event.get("message", ""))
            )
            self._append(
                Static(
                    f"[{color}]{level}[/{color}]  "
                    f"[dim]{source}[/dim]  {message}",
                    classes="log-line",
                )
            )

        elif t == "permission.requested":
            tool_use_id = str(event.get("tool_use_id", ""))
            tool_name = str(event.get("tool_name", ""))
            param_preview = str(event.get("param_preview", ""))
            try:
                focused_repr = repr(self.focused)
            except Exception:
                focused_repr = "?"
            log.info(
                "permission.requested tool=%s id=%s  app.focused=%s",
                tool_name, tool_use_id, focused_repr,
            )
            perm_block = PermissionBlock(
                tool_use_id, tool_name, param_preview
            )
            self._pending_permission_blocks[tool_use_id] = perm_block
            prompt = self._prompt()
            if prompt is not None:
                prompt.disabled = True
                prompt.border_title = "permission required"
            self._append(perm_block)
            select = PermissionSelect(tool_use_id, allow_permanent=tool_name != "git_commit")
            self._mount_permission_select(select)
            log.debug(
                "PermissionSelect mounted before #prompt  pending=%d",
                len(self._pending_permission_blocks),
            )

        elif t == "permission.denied":
            # 处理超时或断连等非用户交互触发的 deny；
            # 用户主动 deny 已由 on_permission_select_decided 处理
            tool_use_id = str(event.get("tool_use_id", ""))
            decision = str(event.get("decision", "denied"))
            if tool_use_id in self._pending_permission_blocks:
                perm_block = self._pending_permission_blocks.pop(
                    tool_use_id, None
                )
                if perm_block is not None:
                    perm_block._resolve(decision)
                try:
                    select = self.query_one(PermissionSelect)
                    select.remove()
                except Exception:
                    pass
                if not self._pending_permission_blocks:
                    p = self._prompt()
                    if p is not None:
                        p.disabled = False
                        p.border_title = (
                            "type a message — enter to send"
                        )
                        p.focus()

# TUI 入口：供 tui/__main__.py 调用
def run(
        host: str,
        port: int,
        replay_run_id: str | None = None,
) -> None:
    app = MyClaudeTuiApp(
        host, port, replay_run_id=replay_run_id
    )
    app.run()
