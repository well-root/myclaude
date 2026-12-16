from __future__ import annotations
import tomllib#符合toml的规范
from dataclasses import dataclass,field
from pathlib import Path
from myclaude.core.workspace import Workspace

@dataclass
class AgentProfile:
    name: str
    description: str
    system_prompt:str
    allowed_tools:list[str]=field(default_factory=list)
    model:str=""

    #寻找响应的角色配置
class AgentProfileLoader:
    _BUILTIN_DIR = Path(__file__).parent / "builtin"

    def __init__(self, workspace: Workspace | None = None) -> None:
        self._workspace = workspace or Workspace()

    def load(self,name:str)->AgentProfile|None:
        if not name or name in (".", "..") or any(c in name for c in "/\\:"):
            return None
        for path in self._search_paths(name):
            if path.is_file():
                try:
                    return self._parse(path,name)

                except Exception:
                    return None
        return None


    #返回load的第一个返回
    def _search_paths(self, name: str) -> list[Path]:
        builtin = self._BUILTIN_DIR / f"{name}.toml"
        global_ = Path("~/.myclaude/agents").expanduser() / f"{name}.toml"
        local = self._workspace.resolve_path(Path(".myclaude/agents") / f"{name}.toml")
        return [local, global_, builtin]

    def _parse(self,path:Path,name:str)->AgentProfile:
        with open(path,"rb") as f:
            data=tomllib.load(f)

        agent=data.get("agent",{})

        return AgentProfile(
            name=name,
            description=agent.get("description",""),
            system_prompt=agent.get("system_prompt","").strip(),
            allowed_tools=agent.get("allowed_tools",[]),
            model=agent.get("model","")

        )
