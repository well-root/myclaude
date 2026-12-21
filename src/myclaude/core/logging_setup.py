from __future__ import annotations
import logging
import logging.handlers
from myclaude.core.trace.privacy import SafeFormatter
import sys
from pathlib import Path
from myclaude.core.config import myclaudeconfig
#定义格式话 日志模板 日志的记录

_TEXT_FMT = 'level=%(levelname)s ts=%(asctime)s source=%(name)s msg="%(message)s"'
_JSON_FMT = '{"level":"%(levelname)s","ts":"%(asctime)s","source":"%(name)s","msg":"%(message)s"}'




#初始化root logger
def setup_logging(config: myclaudeconfig) -> None:
    #当提供了默认参数时，如果属性不存在，则返回该默认值
    level=getattr(logging,config.logging.level.upper(),logging.INFO)
    fmt=_JSON_FMT if config.logging.format=='json' else _TEXT_FMT
    formatter=SafeFormatter(fmt,datefmt="%Y-%m-%dT%H:%M:%S")

    root=logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    stderr_handler=logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    root.addHandler(stderr_handler)

    if config.logging.file:
        log_path = Path(config.logging.file).expanduser()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_path,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
