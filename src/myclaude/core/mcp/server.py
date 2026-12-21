from __future__ import annotations

import logging
import asyncio

from myclaude.core.config import McpServerConfig
from myclaude.core.mcp.client import McpClient
from myclaude.core.mcp.tool import McpTool
from myclaude.core.tools.registry import ToolRegistry

log = logging.getLogger(__name__)


# 管理启动、工具发现、注册、关闭
class McpServerManager:
    def __init__(self) -> None:
        self._clients: dict[str, McpClient] = {}
        self._tools: list[McpTool] = []

    # 依次连接每个 MCP server，发现工具后缓存；失败时记录日志并跳过
    async def start_all(self, servers: list[McpServerConfig]) -> None:
        for cfg in servers:
            client = McpClient()
            try:
                async with asyncio.timeout(15):
                    if cfg.transport == "stdio":
                        await client.connect_stdio(cfg.command, cfg.args, cfg.env or None)
                    elif cfg.transport == "tcp":
                        await client.connect_tcp(cfg.host, cfg.port)
                    else:
                        raise ValueError("unsupported MCP transport")
                    definitions = await client.list_tools()
                tools = [McpTool(client, cfg.name, definition) for definition in definitions]
                self._clients[cfg.name] = client
                self._tools.extend(tools)
            except asyncio.CancelledError:
                await client.close()
                raise
            except Exception as exc:
                await client.close()
                log.warning("mcp: %s could not start (%s)", cfg.name, type(exc).__name__)

    # 将所有已发现的 MCP 工具注册到指定 registry
    def register_tools(self, registry: ToolRegistry) -> None:
        for tool in self._tools:
            registry.register(tool)

    # 返回已发现的 MCP 工具列表（runner 每次 run 注入新 registry）
    def get_tools(self) -> list[McpTool]:
        return list(self._tools)

    # 关闭所有 MCP 连接并终止 stdio 子进程
    async def stop_all(self) -> None:
        for name, client in list(self._clients.items()):
            try:
                await client.close()
                log.info("mcp: server '%s' closed", name)
            except Exception:
                log.warning("mcp: error closing server '%s'", name)
        self._clients.clear()

        self._tools.clear()
