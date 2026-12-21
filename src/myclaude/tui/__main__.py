from __future__ import annotations

import argparse
import logging
import logging.handlers
from myclaude.core.trace.privacy import SafeFormatter
import os
from pathlib import Path

from myclaude.core.config import get_config
from myclaude.tui.app import MyClaudeTuiApp

_DEFAULT_TUI_LOG = "~/.myclaude/logs/tui.log"


# TUI 文件日志初始化：不写 stderr（避免干扰 Textual 渲染），只写滚动文件
def _setup_logging(level: str) -> None:
    log_path = Path(
        os.environ.get("MYCLAUDE_TUI_LOG_FILE", _DEFAULT_TUI_LOG)
    ).expanduser()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(
        SafeFormatter(
            'level=%(levelname)s ts=%(asctime)s '
            'source=%(name)s msg="%(message)s"',
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.DEBUG))
    root.handlers.clear()
    root.addHandler(handler)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="myclaude-tui", description="myclaude TUI"
    )
    parser.add_argument(
        "--replay",
        metavar="RUN_ID",
        help="Replay events from a past run on connect",
    )
    parser.add_argument("--resume", metavar="SESSION_ID", help="Continue a project chat")
    args = parser.parse_args()
    config = get_config()
    _setup_logging(config.logging.level)
    app = MyClaudeTuiApp(
        config.host,
        config.port,
        replay_run_id=args.replay,
        resume_id=args.resume,
    )
    app.run()


# 对应 pyproject.toml 里的入口声明
if __name__ == "__main__":
    main()
