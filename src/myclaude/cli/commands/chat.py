"""Interactive CLI chat and permission prompts on one Core connection."""

from __future__ import annotations

import asyncio
from myclaude.core.session.commands import CONTROL_COMMANDS, message_method
import sys
from concurrent.futures import Future
from threading import Thread
from typing import Any

from myclaude.cli.commands import report_run_failure
from myclaude.cli.commands.projects import format_usage, restore
from myclaude.core.workspace import Workspace
from myclaude.core.bus.envelope import INVALID_PARAMS
from myclaude.core.config import myclaudeconfig
from myclaude.core.transport.socket_client import IpcError, SocketClient

_DECISION_MAP = {
    "y": "allow_once",
    "a": "always_allow",
    "n": "deny_once",
    "d": "always_deny",
}
_HELP = "  y=allow once  a=always allow in project  n=deny once  d=always deny in project"


def _approval_help(event: dict[str, Any]) -> str:
    if event["tool_name"] == "git_commit":
        return "  y=allow once  n=deny once  d=always deny in project"
    return _HELP


class ChatPrinter:
    def __init__(self) -> None:
        self._inline = False
        self.pending: dict[str, dict[str, Any]] = {}
        self.displayed: dict[str, Any] | None = None
        self.ready = asyncio.Event()

    def _ensure_newline(self) -> None:
        if self._inline:
            print()
            self._inline = False

    def show_next(self) -> None:
        if self.displayed is not None or not self.pending:
            return
        self._ensure_newline()
        event = self.displayed = next(iter(self.pending.values()))
        print(f"[permission] {event['tool_name']}  {event.get('param_preview', '')}")
        print(_approval_help(event), flush=True)
        self.ready.set()

    async def handle(self, event: dict[str, Any]) -> None:
        # This callback runs on the socket reader. Never wait for input or an RPC here.
        t = event.get("type")
        if t == "llm.token":
            print(event.get("token", ""), end="", flush=True)
            self._inline = True
        elif t == "tool.call_started":
            self._ensure_newline()
            print(f"[tool] {event.get('tool_name', '')}")
        elif t == "permission.requested":
            self.pending.setdefault(event["tool_use_id"], event)
            self.show_next()
        elif t in ("permission.granted", "permission.denied", "tool.call_failed"):
            expired = self.pending.pop(event["tool_use_id"], None)
            if expired is not None and expired is self.displayed:
                # An input() already in progress cannot safely be handed to a new request.
                print("[permission] request expired. Press Enter to continue.", flush=True)
        elif t == "run.finished" and event.get("status") == "failed":
            self._ensure_newline()
            report_run_failure(event.get("reason"))
        elif t in ("session.waiting_for_input", "session.closed"):
            self._ensure_newline()
            print("[waiting for input]" if t == "session.waiting_for_input" else "session closed.")


async def _readline(prompt: str) -> str:
    # A blocking console read in the default executor would hold up asyncio.run()
    # at shutdown if Core disconnected while the user was away.
    result: Future[str] = Future()

    def read() -> None:
        if not result.set_running_or_notify_cancel():
            return
        try:
            result.set_result(input(prompt))
        except (EOFError, KeyboardInterrupt):
            result.set_exception(EOFError())
        except Exception as exc:
            result.set_exception(exc)

    Thread(target=read, daemon=True, name="chat-input").start()
    return await asyncio.wrap_future(result)


async def _chat_session(client: SocketClient, printer: ChatPrinter, resume: str | None = None) -> None:
    created = await client.send_workspace_command("session.create", {"mode": "chat"})
    session_id = created["session_id"]
    if resume:
        restore(Workspace(), resume, created)
        print(f"[continued from {resume}]")
    await client.send_command("event.subscribe", {
        "topic": ["session.*", "run.*", "tool.*", "llm.token", "permission.*"],
        "scope": f"session:{session_id}",
    })
    print(f"[session: {session_id}]")
    sending = None
    try:
        while True:
            if sending is not None and sending.done():
                await sending
                sending = None

            printer.show_next()
            if sending is not None and printer.displayed is None and not sys.stdin.isatty():
                printer.ready.clear()
                await printer.ready.wait()
                continue

            try:
                content = (await _readline("> ")).strip()
            except (EOFError, KeyboardInterrupt):
                if sending is None and printer.displayed is None:
                    await client.send_command("session.close", {"session_id": session_id})
                return

            if content == "/usage":
                stats = await client.send_command("session.usage", {"session_id": session_id})
                print(format_usage(stats))
                continue
            if content == "/stop":
                result = await client.send_command("run.cancel", {"session_id": session_id})
                if result["cancelled"]:
                    printer.pending.clear()
                    printer.displayed = None
                print("[cancelled]" if result["cancelled"] else "[no active run]")
                continue
            request = printer.displayed
            if request is not None:
                uid = request["tool_use_id"]
                if printer.pending.get(uid) is not request:
                    printer.displayed = None
                    continue
                decision = _DECISION_MAP.get(content.lower())
                if decision is None or (request["tool_name"] == "git_commit" and decision == "always_allow"):
                    print(_approval_help(request))
                    continue
                printer.displayed = None
                printer.pending.pop(uid)
                try:
                    await client.send_command("permission.respond", {
                        "tool_use_id": uid, "decision": decision,
                    })
                except IpcError as exc:
                    if exc.code != INVALID_PARAMS:
                        raise
                    print("[permission] request no longer pending.", file=sys.stderr)
            elif content:
                if sending is not None:
                    if not sending.done():
                        print("[busy] use /stop to interrupt the current run")
                        continue
                    await sending
                    sending = None
                if content.split(maxsplit=1)[0] in CONTROL_COMMANDS:
                    try:
                        result = await client.send_command("session.control", {
                            "session_id": session_id, "content": content,
                        })
                        print(result["text"])
                    except IpcError as exc:
                        print(f"error: {exc}", file=sys.stderr)
                    continue
                if content.split(maxsplit=1)[0] == "/compact":
                    try:
                        summary = await client.send_command("session.compact", {
                            "session_id": session_id, "focus": content[len("/compact"):].strip(),
                        })
                        print(f"[compacted] summary={summary['summary_tokens']} tokens, "
                              f"estimated savings={summary['saved_tokens']} tokens")
                    except IpcError as exc:
                        print(f"error: compact failed ({exc})", file=sys.stderr)
                    continue
                async def send(message):
                    try:
                        await client.send_command(message_method(message), {
                            "session_id": session_id, "content": message,
                        })
                    except IpcError as exc:
                        print(f"error: {exc}", file=sys.stderr)
                sending = asyncio.create_task(send(content))
                sending.add_done_callback(lambda _: printer.ready.set())
    finally:
        if sending is not None:
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)


async def _chat_async(config: myclaudeconfig, resume: str | None = None) -> int:
    client = SocketClient(config.host, config.port)
    try:
        await client.connect()
    except OSError:
        print(f"error: core not running ({config.host}:{config.port})", file=sys.stderr)
        return 1

    printer = ChatPrinter()
    client.on_event(printer.handle)
    reader = asyncio.create_task(client.run_event_loop())
    session = asyncio.create_task(_chat_session(client, printer, resume))
    try:
        done, _ = await asyncio.wait({reader, session}, return_when=asyncio.FIRST_COMPLETED)
        if reader in done:
            await reader
            print("error: connection to core lost", file=sys.stderr)
            return 1
        await session
        return 0
    except (IpcError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        session.cancel()
        reader.cancel()
        await asyncio.gather(session, reader, return_exceptions=True)
        await client.close()


def cmd_chat(config: myclaudeconfig, *, resume: str | None = None) -> None:
    try:
        exit_code = asyncio.run(_chat_async(config, resume))
    except KeyboardInterrupt:
        exit_code = 130
    sys.exit(exit_code)
