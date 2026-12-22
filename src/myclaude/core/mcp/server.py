"""One reconnectable channel per trusted MCP server."""
from __future__ import annotations

import asyncio
import logging

from myclaude.core.config import McpServerConfig
from myclaude.core.mcp.client import McpClient, McpServerUnavailableError, McpToolDef
from myclaude.core.mcp.tool import McpTool
from myclaude.core.tools.registry import ToolRegistry

log = logging.getLogger(__name__)


class _Endpoint:
    def __init__(self, cfg: McpServerConfig):
        self.cfg = cfg
        self.client: McpClient | None = None
        self.definitions: dict[str, McpToolDef] = {}
        self.lock = asyncio.Lock()
        self.closed = False

    async def _disconnect(self) -> None:
        client, self.client = self.client, None
        if client:
            await client.close()

    async def connect(self) -> None:
        if self.closed:
            raise McpServerUnavailableError("Server stopped")
        await self._disconnect()
        client = McpClient()
        cfg = self.cfg
        try:
            async with asyncio.timeout(15):
                if cfg.transport == "stdio":
                    await client.connect_stdio(cfg.command, cfg.args, cfg.env or None)
                elif cfg.transport == "tcp":
                    await client.connect_tcp(cfg.host, cfg.port)
                else:
                    raise ValueError("unsupported MCP transport")
                tools = await client.list_tools()
                definitions = {item.name: item for item in tools}
                if len(definitions) != len(tools) or "" in definitions:
                    raise ValueError("Missing or duplicate MCP tool name")
                if self.closed:
                    raise McpServerUnavailableError("Server stopped")
        except (Exception, asyncio.CancelledError):
            await client.close()
            raise
        self.client = client
        self.definitions = definitions

    async def call(self, definition: McpToolDef, params: dict) -> str:
        # Serialize discovery and dispatch. Only a future call may reconnect
        # after an ambiguous failure, never retry a request already sent.
        async with self.lock:
            if self.closed:
                raise McpServerUnavailableError("Server stopped")
            if self.client is None or not self.client.is_connected():
                try:
                    await self.connect()
                except Exception as exc:
                    raise McpServerUnavailableError("Reconnect failed") from exc
            if self.definitions.get(definition.name) != definition:
                raise McpServerUnavailableError("Tool changed. Start a new turn for the current schema.")
            assert self.client is not None
            try:
                return await self.client.call_tool(definition.name, params)
            except asyncio.CancelledError:
                await self._disconnect()
                raise
            except (McpServerUnavailableError, OSError, asyncio.IncompleteReadError) as exc:
                await self._disconnect()
                raise McpServerUnavailableError("Connection lost, call not replayed") from exc

    async def close(self) -> None:
        self.closed = True
        await self._disconnect()


class McpServerManager:
    def __init__(self) -> None:
        self._endpoints: dict[str, _Endpoint] = {}

    async def start_all(self, servers: list[McpServerConfig]) -> None:
        for cfg in servers:
            endpoint = _Endpoint(cfg)
            try:
                await endpoint.connect()
            except Exception as exc:
                log.warning("mcp: %s could not start (%s)", cfg.name, type(exc).__name__)
                continue
            previous = self._endpoints.get(cfg.name)
            self._endpoints[cfg.name] = endpoint
            if previous:
                await previous.close()

    def register_tools(self, registry: ToolRegistry) -> None:
        for tool in self.get_tools():
            registry.register(tool)

    def get_tools(self) -> list[McpTool]:
        return [McpTool(endpoint, name, definition)
                for name, endpoint in self._endpoints.items()
                for definition in endpoint.definitions.values()]

    async def stop_all(self) -> None:
        endpoints, self._endpoints = self._endpoints, {}
        for name, endpoint in endpoints.items():
            try:
                await endpoint.close()
            except Exception:
                log.warning("mcp: error closing server '%s'", name)
