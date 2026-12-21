from __future__ import annotations

import argparse
from myclaude.cli.commands.projects import chats, permissions, history_store
from myclaude.core.workspace import Workspace
import sys
from myclaude.cli.commands.chat import cmd_chat
from myclaude.cli.commands.trace import cmd_trace
from myclaude.cli.commands.ping import cmd_ping
from myclaude.cli.commands.version import cmd_version
from myclaude.core.config import get_config
from myclaude.core.logging_setup import setup_logging
from myclaude.cli.commands.run import cmd_run
#cli的主入口：解析命令并且发放到子任务
from myclaude.cli.commands.core import (
    cmd_core_start,
    cmd_core_status,
    cmd_core_stop,
)

def main()->None:
    #用于将命令行字符串解析为 Python 对象的对象(ArgumentParser)
    parser = argparse.ArgumentParser(prog="myclaude", description="myclaude CLI")
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("ping", help="Ping the core daemon")
    subparsers.add_parser("chat",help="Start a multi-turn chat session")
    run_parser = subparsers.add_parser("run", help="Run an agent task")
    run_parser.add_argument("--goal", required=True, help="Goal for the agent to accomplish")

    trace_parser = subparsers.add_parser(
        "trace", help="Show the daemon trace timeline"
    )
    trace_parser.add_argument(
        "run_id", nargs="?", default=None,
        help="Only show records for this run_id",
    )
    trace_parser.add_argument(
        "--layer", choices=["ipc", "event", "llm"],
        help="Filter by layer",
    )
    trace_parser.add_argument(
        "--direction",
        choices=[
            "CLIENT→CORE",
            "CORE→CLIENT",
            "CORE",
            "CORE→LLM",
            "LLM→CORE",
        ],
        help="Filter by direction",
    )
    trace_parser.add_argument(
        "--raw", action="store_true",
        help="Print raw NDJSON",
    )
    trace_parser.add_argument(
        "--follow", "-f", action="store_true",
        help="Follow the file like tail -f",
    )


    core_parser = subparsers.add_parser("core", help="Manage the core daemon")
    core_sub = core_parser.add_subparsers(dest="core_command")
    core_sub.add_parser("start", help="Start the daemon")
    core_sub.add_parser("status", help="Show daemon status")
    core_sub.add_parser("stop", help="Stop the daemon")

    sessions = subparsers.add_parser("sessions", help="List local chats in this project")
    sessions.add_argument("--rename", nargs=2, metavar=("SESSION_ID", "TITLE"))
    subparsers.add_parser("continue", help="Continue the latest local chat")
    resume = subparsers.add_parser("resume", help="Continue a chat in a new session")
    resume.add_argument("session_id", nargs="?")
    policy = subparsers.add_parser("permissions", help="Manage this project's saved tool permissions")
    policy.add_argument("action", choices=["list", "allow", "deny", "revoke"], nargs="?", default="list")
    policy.add_argument("tool", nargs="?")
    args = parser.parse_args()


    if args.version:
        cmd_version()
        return

    config = get_config()
    setup_logging(config)

    if args.command == "permissions":
        try:
            print(permissions(Workspace(), args.action, args.tool))
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    elif args.command in {"sessions", "resume", "continue"}:
        if getattr(args, "rename", None):
            try:
                history_store().rename_chat(Workspace(), *args.rename)
            except (ValueError, OSError) as exc:
                parser.error(str(exc))
        rows = chats(Workspace())
        if args.command == "sessions":
            for s in rows:
                print(s.id, s.updated_at, s.status, repr(s.title))
            return
        sid = getattr(args, "session_id", None) or (rows[0].id if rows else None)
        if sid is None or not any(s.id == sid for s in rows):
            parser.error("No matching session in this workspace")
        cmd_chat(config, resume=sid)
    elif args.command=="ping":
        cmd_ping(config)

    elif args.command=="chat":
        cmd_chat(config)

    elif args.command=="run":
        cmd_run(args.goal,config)

    elif args.command == "core":
        if args.core_command == "start":
            cmd_core_start(config)
        elif args.core_command == "status":
            cmd_core_status(config)
        elif args.core_command == "stop":
            cmd_core_stop(config)
        else:
            core_parser.print_help()
            sys.exit(1)
    elif args.command == "trace":
        cmd_trace(
            config,
            args.run_id,
            layer=args.layer,
            direction=args.direction,
            raw=args.raw,
            follow=args.follow,
        )

    else:
        parser.print_help()
        sys.exit(1)
