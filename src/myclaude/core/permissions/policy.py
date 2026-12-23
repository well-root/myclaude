from __future__ import annotations
import re
from dataclasses import dataclass,field
from enum import StrEnum
from typing import Any
from myclaude.core.workspace import Workspace, is_sensitive_path

#许可类型
class PermissionDecision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


# 检测 bash 命令是否操作 cwd 之外路径的正则规则列表（强制触发 ASK，不可被 allow_patterns 绕过）
OUTSIDE_CWD_HEURISTICS: list[str] = [
    r"(^|\s)/[^\s]",  # POSIX absolute path
    r"(^|\s)~",  # tilde home
    r"(^|\s)\.\.(/|\\|$|\s)",  # parent traversal (/ or \)
    r"\$\{?HOME\b",  # $HOME variable
    r"\$\{?PWD\b",  # $PWD variable
    r"(^|\s|;|&&|\|\|)cd(\s|$)",  # explicit cd
    r"(^|\s)[A-Za-z]:[\\/]",  # Windows drive path C:\ or C:/
    r"%USERPROFILE%",  # Windows home env var
    r"%HOMEDRIVE%|%HOMEPATH%",  # Windows home components
    r"%TEMP%|%TMP%",  # Windows temp dirs
    r"(^|\s)\\\\",  # UNC path \\server\share
    r"\$env:(USERPROFILE|HOMEPATH|TEMP|TMP)",  # PowerShell env vars
]

_OUTSIDE_CWD_RE: list[re.Pattern[str]] = [re.compile(p) for p in OUTSIDE_CWD_HEURISTICS]


# 判断 bash 命令是否命中 outside-cwd 启发式规则
def matches_outside_cwd(command: str) -> bool:
    normalized = re.sub(r"""["']""", "", command)
    return any(pat.search(normalized) for pat in _OUTSIDE_CWD_RE)


def _requires_shell_review(command: str) -> bool:
    if matches_outside_cwd(command):
        return True
    # Best effort only. Shell expansion and scripts require a separate sandbox.
    words = re.split(r"""[\s"'|&;<>()=:,]+""", command)
    return any(is_sensitive_path(word) or ".." in re.split(r"[/\\]", word)
               for word in words if word)


def blocked_file_request(
    tool_name: str, params: dict[str, Any], workspace: Workspace | None
) -> bool:
    if tool_name in {"git_commit", "git_diff"}:
        paths = params.get("paths", [])
        root = workspace or Workspace()
        return not isinstance(paths, list) or any(
            not isinstance(p, str) or not root.can_access(p) for p in paths
        )
    if tool_name not in {"read_file", "write_file", "edit_file", "list_dir", "glob", "grep", "lsp", "repo_map"} or "path" not in params:
        return False
    path = params["path"]
    return not isinstance(path, str) or not (workspace or Workspace()).can_access(path)

@dataclass
class ToolPolicy:
    default:PermissionDecision
    allow_patterns:list[str]=field(default_factory=list)
    deny_patterns:list[str]=field(default_factory=list)


DEFAULT_POLICIES: dict[str, ToolPolicy] = {
    "bash":       ToolPolicy(default=PermissionDecision.ASK),
    "write_file": ToolPolicy(default=PermissionDecision.ASK),
    "edit_file":  ToolPolicy(default=PermissionDecision.ASK),
    "glob":       ToolPolicy(default=PermissionDecision.ALLOW),
    "repo_map":   ToolPolicy(default=PermissionDecision.ALLOW),
    "grep":       ToolPolicy(default=PermissionDecision.ALLOW),
    "read_file":  ToolPolicy(default=PermissionDecision.ALLOW),
    "list_dir":   ToolPolicy(default=PermissionDecision.ALLOW),
    "note_save":  ToolPolicy(default=PermissionDecision.ALLOW),
}

# 未在当前策略表中登记的工具默认需要审批。
UNKNOWN_TOOL_POLICY = ToolPolicy(default=PermissionDecision.ASK)

# bash 参数中展示用的关键字段映射
_PREVIEW_KEY: dict[str, str] = {
    "bash":       "command",
    "read_file":  "path",
    "write_file": "path",
    "edit_file": "path",
    "list_dir":   "path",
    "note_save":  "content",
}
_PREVIEW_MAX = 60

#权限的审核
def param_preview(tool_name:str,params:dict[str,Any])->str:
    key=_PREVIEW_KEY.get(tool_name)
    if key and key in params:
        val = " ".join(str(params[key]).split())
        if len(val) > _PREVIEW_MAX:
            val = val[:_PREVIEW_MAX] + "…"
        return f"{key}={val!r}"
    snippet = str(params)
    return snippet[:_PREVIEW_MAX] if len(snippet) > _PREVIEW_MAX else snippet


def evaluate(
    tool_name: str,
    params: dict[str, Any],
    policy: ToolPolicy | None = None,
    *,
    session_decision: str | None = None,
    persistent_decision: str | None = None,
    workspace: Workspace | None = None,
) -> PermissionDecision:
    """纯决策函数。拒绝优先，目录外检查只收紧自动允许的命令。"""
    if blocked_file_request(tool_name, params, workspace):
        return PermissionDecision.DENY
    if policy is None:
        policy = DEFAULT_POLICIES.get(tool_name, UNKNOWN_TOOL_POLICY)

    command = str(params.get("command", "")) if tool_name == "bash" else ""
    saved = (session_decision, persistent_decision)
    if PermissionDecision.DENY in saved:
        return PermissionDecision.DENY
    if tool_name == "git_commit":
        return PermissionDecision.DENY if policy.default == PermissionDecision.DENY else PermissionDecision.ASK
    if command and any(re.search(pattern, command) for pattern in policy.deny_patterns):
        return PermissionDecision.DENY

    decision = policy.default
    if PermissionDecision.ALLOW in saved or (
        command and any(re.search(pattern, command) for pattern in policy.allow_patterns)
    ):
        decision = PermissionDecision.ALLOW

    if decision == PermissionDecision.ALLOW and command and _requires_shell_review(command):
        return PermissionDecision.ASK
    return decision
