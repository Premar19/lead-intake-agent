"""Connects to the CRM and Sheets MCP servers over stdio and exposes a simple call()."""
from __future__ import annotations

import json
import os
import sys
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVERS = {
    "crm": "leadagent.mcp_servers.crm_server",
    "sheets": "leadagent.mcp_servers.sheets_server",
}


class ToolError(RuntimeError):
    pass


class ToolHub:
    def __init__(self, servers: dict[str, str] | None = None):
        self.servers = servers or SERVERS
        self.sessions: dict[str, ClientSession] = {}
        self._stack = AsyncExitStack()

    async def __aenter__(self) -> "ToolHub":
        env = {**os.environ}
        for name, module in self.servers.items():
            params = StdioServerParameters(command=sys.executable, args=["-m", module], env=env)
            read, write = await self._stack.enter_async_context(stdio_client(params))
            session = await self._stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            self.sessions[name] = session
        return self

    async def __aexit__(self, *exc) -> None:
        await self._stack.aclose()

    async def list_tools(self) -> dict[str, list[str]]:
        out = {}
        for name, s in self.sessions.items():
            res = await s.list_tools()
            out[name] = [t.name for t in res.tools]
        return out

    async def call(self, server: str, tool: str, args: dict[str, Any]) -> Any:
        res = await self.sessions[server].call_tool(tool, args)
        if getattr(res, "is_error", False) or getattr(res, "isError", False):
            raise ToolError(f"{server}.{tool} failed: {_text(res)}")
        structured = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
        if structured is not None:
            # Non-object return values are wrapped as {"result": ...} by the server SDK.
            return structured.get("result", structured) if isinstance(structured, dict) and set(structured) == {"result"} else structured
        txt = _text(res)
        try:
            return json.loads(txt)
        except (TypeError, ValueError):
            return txt


def _text(res: Any) -> str:
    parts = [getattr(c, "text", "") for c in (getattr(res, "content", None) or [])]
    return "\n".join(p for p in parts if p)
