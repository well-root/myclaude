#bash 执行工具
from __future__ import  annotations
from contextlib import nullcontext
from myclaude.core.config import ShellConfig
from myclaude.core.resources import Scheduler
from myclaude.core.shell import execute_shell

from pydantic import ConfigDict,Field,BaseModel

from myclaude.core.tools.base import ToolResult, WorkspaceTool

MAX_OUTPUT_BYTES = 64 * 1024  # 64 KB
DEFAULT_TIMEOUT = 60

class BashParams(BaseModel):
    model_config=ConfigDict(extra="ignore")
    command: str
    timeout: int=Field(default=DEFAULT_TIMEOUT,ge=1,le=120)


#执行一个 shell 命令并返回其输出（标准输出和标准错误合并）。非交互式——需要用户输入的命令会挂起并超时。优先使用简短、专注的命令。输出截断为 64 KB。在 Windows 上，命令通过 cmd.exe 运行。
class BashTool(WorkspaceTool):
    params_model = BashParams
    name = "bash"
    description = (
        "Execute a shell command and return its output (stdout + stderr combined). "
        "Non-interactive only — commands requiring user input will hang and time out. "
        "Prefer short, focused commands. Output is truncated at 64 KB. "
        "On Windows the command runs through cmd.exe."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Shell command to execute.",
            },
            "timeout": {
                "type": "integer",
                "description": (
                    f"Maximum seconds to wait "
                    f"(default {DEFAULT_TIMEOUT}, max 120)."
                ),
            },
        },
        "required": ["command"],
    }


    def __init__(self, workspace=None, *, shell: ShellConfig | None = None,
                 scheduler: Scheduler | None = None):
        super().__init__(workspace)
        self.shell = shell or ShellConfig()
        self.scheduler = scheduler
        if self.shell.mode == "docker":
            self.description = "Run /bin/sh in a network-free container with a read-only project snapshot."

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = BashParams.model_validate(params)
        try:
            async with self.scheduler.shells if self.scheduler else nullcontext():
                code, output = await execute_shell(self.workspace, self.shell, p.command, p.timeout)
        except TimeoutError:
            return ToolResult(f"[timeout after {p.timeout}s]", is_error=True, error_type="timeout")
        except (OSError, ValueError) as exc:
            return ToolResult(str(exc), is_error=True, error_type="runtime_error")
        if code:
            return ToolResult(f"[exit {code}] {output}", is_error=True, error_type="runtime_error")
        return ToolResult(content=output or "[no output]")
