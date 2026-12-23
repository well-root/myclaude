from __future__ import annotations
from pathlib import Path

import os
from dotenv import dotenv_values
import tomllib
from dataclasses import dataclass,field
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from myclaude.core.workspace import Workspace

_DEFAULT_TRACE_FILE = "~/.myclaude/traces/daemon.jsonl"
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 7437
_DEFAULT_LOG_LEVEL = "INFO"
_DEFAULT_LOG_FILE = "~/.myclaude/logs/core.log"
_DEFAULT_LOG_FORMAT = "text"  # "text" | "json"
_DEFAULT_CONFIG_PATH = "~/.myclaude/config.toml"
_DEFAULT_MAX_STEP=20
_DEFAULT_MODEL="deepseek-flash"
#定义LLM和Agent
@dataclass
class AgentConfig:
    max_steps: int = _DEFAULT_MAX_STEP

@dataclass
class LlmConfig:
    default_model: str = _DEFAULT_MODEL
    router: str = "static"
    long_context_model: str = ""
    long_context_chars: int = 32000
    compact_model: str = ""

@dataclass
class TraceConfig:
    trace_file: str = _DEFAULT_TRACE_FILE
    enabled:bool=True
    include_llm_payload: bool = False
    max_bytes: int = 10485760
    backups: int = 5


#定义loggingconfig
@dataclass
class LoggingConfig:
    level: str = _DEFAULT_LOG_LEVEL
    file: str = _DEFAULT_LOG_FILE
    format: str = _DEFAULT_LOG_FORMAT

@dataclass
class PermissionConfig:
    timeout_s:float=60.0

@dataclass
class CompactionConfig:
    auto_threshold: float = 0.0  # context_pct 触发自动压缩的阈值（0 表示禁用）
    tool_result_limit: int = 8_000  # tool_result 截断触发字符数
    tool_result_keep: int = 4_000  # 截断后保留的前缀字符数

@dataclass
class McpServerConfig:
    name:str
    transport:str="stdio"
    command:str=""
    args:list[str]=field(default_factory=list)
    env:dict[str,str]=field(default_factory=dict)
    host:str="localhost"
    port:int=3000 #host和port是给TCP的

@dataclass
class McpConfig:
    servers: list[McpServerConfig] = field(default_factory=list)



class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class BudgetConfig(Settings):
    max_tokens_per_run: int = Field(0, ge=0)
    max_tokens_per_session: int = Field(0, ge=0)
    max_cost_per_session: float = Field(0, ge=0)
    input_per_million: float = Field(0, ge=0)
    output_per_million: float = Field(0, ge=0)


class LimitConfig(Settings):
    model_calls: int = Field(4, ge=1)
    model_calls_per_session: int = Field(2, ge=1)
    shells: int = Field(2, ge=1)
    background: int = Field(8, ge=1)
    background_per_session: int = Field(3, ge=1)


class WorkflowConfig(Settings):
    before_write: str = Field("", max_length=2048)
    after_write: str = Field("", max_length=2048)
    auto_review: bool = False
    retrieve: bool = False
    lsp_command: list[str] = Field(default_factory=list, max_length=64)

    @field_validator("lsp_command")
    @classmethod
    def absolute_server(cls, args):
        if args and (not Path(args[0]).is_absolute() or Path(args[0]).suffix.lower() in {".bat", ".cmd"}):
            raise ValueError("Expected an absolute executable path")
        return args

    test_command: str = Field("", max_length=2048)


class ShellConfig(Settings):
    mode: Literal["local", "docker"] = "local"
    image: str = Field("alpine:3.21", pattern=r"^[A-Za-z0-9][A-Za-z0-9_./:@-]*$")
    cpus: float = Field(1, gt=0)
    memory_mb: int = Field(512, ge=32)
    pids: int = Field(128, ge=4)
    snapshot_mb: int = Field(128, ge=1)


#定义myclaudeconfig
@dataclass
class myclaudeconfig:
    host: str = _DEFAULT_HOST
    port: int = _DEFAULT_PORT
    allow_global_events: bool = False
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    trace:TraceConfig=field(default_factory=TraceConfig)
    permission:PermissionConfig=field(default_factory=PermissionConfig)
    compaction:CompactionConfig=field(default_factory=CompactionConfig)
    mcp:McpConfig=field(default_factory=McpConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    limits: LimitConfig = field(default_factory=LimitConfig)
    workflow: WorkflowConfig = field(default_factory=WorkflowConfig)
    shell: ShellConfig = field(default_factory=ShellConfig)



# Only documented project options may enter the daemon environment. In
# particular, Windows environment names are case-insensitive.
_DOTENV_KEYS = {
    "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "MYCLAUDE_LLM_DEFAULT_MODEL",
    "MYCLAUDE_LOG_LEVEL", "MYCLAUDE_LOG_FORMAT", "MYCLAUDE_MAX_STEPS",
    "MYCLAUDE_PERMISSION_TIMEOUT_S", "MYCLAUDE_COMPACT_THRESHOLD",
    "MYCLAUDE_COMPACT_TOOL_LIMIT", "MYCLAUDE_COMPACT_TOOL_KEEP",
}


def get_config()->myclaudeconfig:
    for key, value in dotenv_values(".env").items():
        if value is not None and key in _DOTENV_KEYS:
            os.environ.setdefault(key, value)
    return _read_config(Workspace())


def get_workspace_config(workspace: Workspace) -> myclaudeconfig:
    """Load a session snapshot without altering the daemon's environment."""
    try:
        return _read_config(workspace)
    except SystemExit as exc:
        # 命令行的配置错误可以退出，单个会话配置错误不能终止守护进程。
        raise ValueError(str(exc)) from exc


def _read_config(workspace: Workspace) -> myclaudeconfig:
    config = myclaudeconfig()

    explicit = os.environ.get("MYCLAUDE_CONFIG")
    if explicit:
        config_paths = [Path(explicit).expanduser()]
    else:
        config_paths = [
            Path(_DEFAULT_CONFIG_PATH).expanduser(),
            workspace.resolve_path(".myclaude/config.toml"),
        ]

    for position, config_path in enumerate(config_paths):
        if config_path.is_file():
            try:
                with open(config_path, "rb") as f:
                    data = tomllib.load(f)
            except tomllib.TOMLDecodeError as e:
                raise SystemExit(f"Config parse error({config_path}): {e}") from e
            if position:
                for section in ("core", "logging", "mcp", "shell", "limits", "budget", "trace", "workflow"):
                    data.pop(section, None)
            _apply_toml(config, data)
    _apply_env(config)
    return config

#解析toml文件并且写入config,若有错误推出进程
def _apply_toml(config:myclaudeconfig,data:dict[str,Any])->None:
    unknown=set(data.keys())-{"core","logging","agent","llm","trace","permission","compaction","mcp","budget","limits","shell","workflow"}
    if unknown:
        raise SystemExit(f"Unknown top-level config keys: {', '.join(sorted(unknown))}")
    for name, cls in (("workflow", WorkflowConfig), ("limits", LimitConfig), ("shell", ShellConfig), ("budget", BudgetConfig)):
        if name in data:
            try:
                setattr(config, name, cls.model_validate(data[name]))
            except ValidationError as exc:
                raise SystemExit(f"Invalid [{name}] settings: {exc.errors(include_input=False)}") from exc
    budget = config.budget
    if budget.max_cost_per_session and not (budget.input_per_million and budget.output_per_million):
        raise SystemExit("Cost limits require both positive per-million rates")
    if "core" in data:
        core=data["core"]
        if not isinstance(core,dict):
            #SystemExit是系统推出并且返回
            raise SystemExit("Config error: [core] must be a table")
        unknown_core:set[str]=set(core.keys())-{"host","port"}

        if unknown_core:
            raise SystemExit(f"Unknown [core] keys: {', '.join(sorted(unknown_core))}")
        if "host" in core:
            val = core["host"]
            if not isinstance(val, str):
                raise SystemExit("Config error: core.host must be a string")
            config.host = val
        if "port" in core:
            val = core["port"]
            if not isinstance(val, int):
                raise SystemExit("Config error: core.port must be an integer")
            config.port = val



    if "logging" in data:
        log = data["logging"]
        if not isinstance(log, dict):
            raise SystemExit("Config error: [logging] must be a table")
        unknown_log: set[str] = set(log.keys()) - {"level", "file", "format"}
        if unknown_log:
            raise SystemExit(f"Unknown [logging] keys: {', '.join(sorted(unknown_log))}")
        for key in ("level", "file", "format"):
            if key in log:
                val = log[key]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: logging.{key} must be a string")
                setattr(config.logging, key, val)


    if "agent" in data:
        agent = data["agent"]
        if not isinstance(agent, dict):
            raise SystemExit("Config error: [agent] must be a table")
        unknown_agent = set(agent.keys()) - {"max_steps"}
        if unknown_agent:
            raise SystemExit(f"Unknown [agent] keys: {', '.join(sorted(unknown_agent))}")
        if "max_steps" in agent:
            val = agent["max_steps"]
            if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
                raise SystemExit("Config error: agent.max_steps must be a positive integer")
            config.agent.max_steps = val

    if "llm" in data:
        llm = data["llm"]
        if not isinstance(llm, dict):
            raise SystemExit("Config error: [llm] must be a table")
        model_fields = ("default_model", "router", "long_context_model", "compact_model")
        unknown_llm = set(llm) - {*model_fields, "long_context_chars"}
        if unknown_llm:
            raise SystemExit(f"Unknown [llm] keys: {', '.join(sorted(unknown_llm))}")
        if "long_context_chars" in llm:
            size = llm["long_context_chars"]
            if type(size) is not int or size <= 0:
                raise SystemExit("Config error: llm.long_context_chars must be a positive integer")
            config.llm.long_context_chars = size
        for key in model_fields:
            if key in llm:
                val = llm[key]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: llm.{key} must be a string")
                if key == "router" and val not in ("static", "rule_based"):
                    raise SystemExit("Config error: llm.router must be static or rule_based")
                if key == "default_model" and not val.strip():
                    raise SystemExit("Config error: llm.default_model cannot be empty")
                setattr(config.llm, key, val.strip())


    if "trace" in data:
        trace = data["trace"]
        if not isinstance(trace, dict):
            raise SystemExit("Config error: [trace] must be a table")
        unknown_trace = set(trace.keys()) - {
            "enabled", "file", "include_llm_payload", "max_bytes", "backups"
        }
        if unknown_trace:
            raise SystemExit(
                "Unknown [trace] keys: "
                + ", ".join(sorted(unknown_trace))
            )

        for key in ("max_bytes", "backups"):
            if key in trace:
                if type(trace[key]) is not int or trace[key] < 1:
                    raise SystemExit(f"Config error: trace.{key} must be a positive integer")
                setattr(config.trace, key, trace[key])
        if "enabled" in trace:
            val = trace["enabled"]
            if not isinstance(val, bool):
                raise SystemExit(
                    "Config error: trace.enabled must be a boolean"
                )
            config.trace.enabled = val

        if "file" in trace:
            val = trace["file"]
            if not isinstance(val, str):
                raise SystemExit(
                    "Config error: trace.file must be a string"
                )
            config.trace.trace_file = val

        if "include_llm_payload" in trace:
            val = trace["include_llm_payload"]
            if not isinstance(val, bool):
                raise SystemExit(
                    "Config error: trace.include_llm_payload "
                    "must be a boolean"
                )
            config.trace.include_llm_payload = val

    if "permission" in data:
        perm = data["permission"]
        if not isinstance(perm, dict):
            raise SystemExit("Config error: [permission] must be a table")
        unknown_perm: set[str] = set(perm.keys()) - {"timeout_s"}
        if unknown_perm:
            raise SystemExit(
                "Unknown [permission] keys: "
                + ", ".join(sorted(unknown_perm))
            )
        if "timeout_s" in perm:
            val = perm["timeout_s"]
            if not isinstance(val, (int, float)) or val < 0:
                raise SystemExit(
                    "Config error: permission.timeout_s "
                    "must be a non-negative number"
                )
            config.permission.timeout_s = float(val)

    if "compaction" in data:
        comp = data["compaction"]
        if not isinstance(comp, dict):
            raise SystemExit("Config error: [compaction] must be a table")
        unknown_comp: set[str] = set(comp.keys()) - {
            "auto_threshold", "tool_result_limit", "tool_result_keep"
        }
        if unknown_comp:
            raise SystemExit(
                "Unknown [compaction] keys: "
                + ", ".join(sorted(unknown_comp))
            )
        if "auto_threshold" in comp:
            val = comp["auto_threshold"]
            if (
                    not isinstance(val, (int, float))
                    or isinstance(val, bool)
                    or not (0.0 <= val <= 1.0)
            ):
                raise SystemExit(
                    "Config error: compaction.auto_threshold "
                    "must be between 0 and 1"
                )
            config.compaction.auto_threshold = float(val)
        if "tool_result_limit" in comp:
            val = comp["tool_result_limit"]
            if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
                raise SystemExit(
                    "Config error: compaction.tool_result_limit "
                    "must be a positive integer"
                )
            config.compaction.tool_result_limit = val
        if "tool_result_keep" in comp:
            val = comp["tool_result_keep"]
            if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
                raise SystemExit(
                    "Config error: compaction.tool_result_keep "
                    "must be a positive integer"
                )
            config.compaction.tool_result_keep = val
        if config.compaction.tool_result_keep >= config.compaction.tool_result_limit:
            raise SystemExit(
                "Config error: compaction.tool_result_keep "
                "must be smaller than compaction.tool_result_limit"
            )

    if "mcp" in data:
        mcp = data["mcp"]
        if not isinstance(mcp, dict) or set(mcp) - {"servers"}:
            raise SystemExit("Config error: expected [mcp] with servers")
        servers = mcp.get("servers", [])
        if not isinstance(servers, list):
            raise SystemExit("Config error: mcp.servers must be an array")
        parsed = {}
        for i, raw in enumerate(servers):
            error = f"Config error: invalid mcp.servers[{i}]"
            if not isinstance(raw, dict):
                raise SystemExit(error)
            name = raw.get("name")
            if not isinstance(name, str) or not name.strip() or name in parsed:
                raise SystemExit(error + " name")
            kind = raw.get("transport", "stdio")
            if kind == "stdio":
                command = raw.get("command")
                args, env = raw.get("args", []), raw.get("env", {})
                if (set(raw) - {"name", "transport", "command", "args", "env"}
                        or not isinstance(command, str) or not command.strip()
                        or not isinstance(args, list) or not all(isinstance(a, str) for a in args)
                        or not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values())):
                    raise SystemExit(error + " stdio settings")
            elif kind == "tcp":
                port, host = raw.get("port"), raw.get("host", "localhost")
                if (set(raw) - {"name", "transport", "host", "port"}
                        or type(port) is not int or not 1 <= port <= 65535
                        or not isinstance(host, str) or not host.strip()):
                    raise SystemExit(error + " TCP settings")
            else:
                raise SystemExit(error + " transport")
            parsed[name] = McpServerConfig(**raw)
        config.mcp.servers = list(parsed.values())


#布尔解析器
def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise SystemExit(
        f"Config error: {name} must be a boolean, got: {raw!r}"
    )


#myclaude的环境变量覆盖config
def _apply_env(config:myclaudeconfig)->None:
    config.allow_global_events = _env_bool("MYCLAUDE_ALLOW_GLOBAL_EVENTS", False)
    host=os.environ.get("MYCLAUDE_HOST")
    if host is not None:
        config.host=host

    port_str=os.environ.get("MYCLAUDE_PORT")
    if port_str is not None:
        try:
            config.port=int(port_str)
        except ValueError:
            raise SystemExit(f"Config error: MYCLAUDE_PORT must be an integer, got: {port_str!r}")


    log_level=os.environ.get("MYCLAUDE_LOG_LEVEL")
    if log_level is not None:
        config.logging.level=log_level

    log_file=os.environ.get("MYCLAUDE_LOG_FILE")
    if log_file is not None:
        config.logging.file=log_file

    log_format=os.environ.get("MYCLAUDE_LOG_FORMAT")
    if log_format is not None:
        config.logging.format=log_format

    max_steps_str = os.environ.get("MYCLAUDE_MAX_STEPS")
    if max_steps_str is not None:
        try:
            val = int(max_steps_str)
        except ValueError:
            raise SystemExit(
                f"Config error: MYCLAUDE_MAX_STEPS must be an integer, got: {max_steps_str!r}"
            )

        if val <= 0:
            raise SystemExit(
                "Config error: MYCLAUDE_MAX_STEPS must be a positive integer,"
                f" got: {max_steps_str!r}"
            )
        config.agent.max_steps = val

    default_model = os.environ.get("MYCLAUDE_LLM_DEFAULT_MODEL")
    if default_model is not None:
        config.llm.default_model = default_model





    config.trace.enabled = _env_bool(
        "MYCLAUDE_TRACE_ENABLED", config.trace.enabled
    )

    trace_file = os.environ.get("MYCLAUDE_TRACE_FILE")
    if trace_file is not None:
        config.trace.trace_file = trace_file

    config.trace.include_llm_payload = _env_bool(
        "MYCLAUDE_TRACE_INCLUDE_LLM_PAYLOAD",
        config.trace.include_llm_payload,
    )



    perm_timeout = os.environ.get("MYCLAUDE_PERMISSION_TIMEOUT_S")
    if perm_timeout is not None:
        try:
            val = float(perm_timeout)
            if val < 0:
                raise SystemExit(
                    "Config error: MYCLAUDE_PERMISSION_TIMEOUT_S "
                    f"must be >= 0, got: {perm_timeout!r}"
                )
            config.permission.timeout_s = val
        except ValueError:
            raise SystemExit(
                "Config error: MYCLAUDE_PERMISSION_TIMEOUT_S "
                f"must be a number, got: {perm_timeout!r}"
            )
    compact_threshold = os.environ.get("MYCLAUDE_COMPACT_THRESHOLD")
    if compact_threshold is not None:
        try:
            threshold_val = float(compact_threshold)
        except ValueError:
            raise SystemExit(
                "Config error: MYCLAUDE_COMPACT_THRESHOLD "
                f"must be a number, got: {compact_threshold!r}"
            )
        if not (0.0 <= threshold_val <= 1.0):
            raise SystemExit(
                "Config error: MYCLAUDE_COMPACT_THRESHOLD "
                f"must be between 0 and 1, got: {compact_threshold!r}"
            )
        config.compaction.auto_threshold = threshold_val

    compact_tool_limit = os.environ.get("MYCLAUDE_COMPACT_TOOL_LIMIT")
    if compact_tool_limit is not None:
        try:
            limit_val = int(compact_tool_limit)
        except ValueError:
            raise SystemExit(
                "Config error: MYCLAUDE_COMPACT_TOOL_LIMIT "
                f"must be an integer, got: {compact_tool_limit!r}"
            )
        if limit_val <= 0:
            raise SystemExit(
                "Config error: MYCLAUDE_COMPACT_TOOL_LIMIT "
                f"must be a positive integer, got: {compact_tool_limit!r}"
            )
        config.compaction.tool_result_limit = limit_val

    compact_tool_keep = os.environ.get("MYCLAUDE_COMPACT_TOOL_KEEP")
    if compact_tool_keep is not None:
        try:
            keep_val = int(compact_tool_keep)
        except ValueError:
            raise SystemExit(
                "Config error: MYCLAUDE_COMPACT_TOOL_KEEP "
                f"must be an integer, got: {compact_tool_keep!r}"
            )
        if keep_val <= 0:
            raise SystemExit(
                "Config error: MYCLAUDE_COMPACT_TOOL_KEEP "
                f"must be a positive integer, got: {compact_tool_keep!r}"
            )
        config.compaction.tool_result_keep = keep_val

    if config.compaction.tool_result_keep >= config.compaction.tool_result_limit:
        raise SystemExit(
            "Config error: compaction.tool_result_keep "
            "must be smaller than compaction.tool_result_limit"
        )
