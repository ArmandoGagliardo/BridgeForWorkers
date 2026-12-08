"""Collegamento MCP ai runtime."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

from bridge_gateway import mcp_tool_to_function
from mcp import Client, StdioServerParameters

from .agents import ToolHost

log = logging.getLogger("bridge.tools")


def local_runtime(workspace: Path, data_dir: Path) -> StdioServerParameters:
    """Runtime su questa macchina, avviato dal server come processo figlio (stdio)."""
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "bridge_runtime", "--transport", "stdio", "--workspace", str(workspace), "--data", str(data_dir)],
    )


class McpToolHost(ToolHost):
    """Un runtime MCP, raggiunto via URL (Streamable HTTP) o avviato in locale (stdio).

    La connessione vive in un task dedicato, cosi' si apre e si chiude sempre nello
    stesso task qualunque sia il chiamante. Se cade, la chiamata successiva la riapre una volta.
    """

    def __init__(self, target: str | StdioServerParameters):
        self.target = target
        self._client: Client | None = None
        self._task: asyncio.Task | None = None
        self._closing: asyncio.Event | None = None
        self._lock = asyncio.Lock()
        self._actions: set[str] = set()  # azioni registrate esposte come strumenti

    @property
    def description(self) -> str:
        return self.target if isinstance(self.target, str) else "locale (stdio)"

    async def _hold(self, ready: asyncio.Future, closing: asyncio.Event) -> None:
        try:
            async with Client(self.target) as client:
                self._client = client
                ready.set_result(None)
                await closing.wait()
        except BaseException as e:
            if not ready.done():
                ready.set_exception(e)
            elif not isinstance(e, asyncio.CancelledError):
                log.warning("connessione al runtime terminata: %s", e)
        finally:
            self._client = None

    async def start(self) -> None:
        async with self._lock:
            await self._close_unlocked()
            ready: asyncio.Future = asyncio.get_running_loop().create_future()
            self._closing = asyncio.Event()
            self._task = asyncio.get_running_loop().create_task(self._hold(ready, self._closing), name="bridge-runtime-connection")
            await ready

    async def close(self) -> None:
        async with self._lock:
            await self._close_unlocked()

    async def _close_unlocked(self) -> None:
        if self._task is not None and self._closing is not None:
            self._closing.set()
            try:
                await asyncio.wait_for(self._task, timeout=15)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                self._task.cancel()
        self._task, self._closing, self._client = None, None, None

    async def _client_or_start(self) -> Client:
        if self._client is None:
            await self.start()
        assert self._client is not None
        return self._client

    async def list_tools(self) -> list[dict[str, Any]]:
        """Strumenti del runtime piu' le azioni registrate, ciascuna come strumento con il nome del suo id."""
        client = await self._client_or_start()
        tools = [mcp_tool_to_function(t) for t in (await client.list_tools()).tools]
        names = {t["function"]["name"] for t in tools}
        actions: set[str] = set()
        if "action_list" in names:
            is_error, listed = await self.call_tool("action_list", {})
            for a in [] if is_error else listed["actions"]:
                if a["id"] in names:
                    continue  # un'azione non nasconde mai uno strumento del runtime
                actions.add(a["id"])
                tools.append({"type": "function", "function": {
                    "name": a["id"],
                    "description": f"Registered action {a['id']} {a['version']}: {a['description']}",
                    "parameters": a["parameters"],
                }})
        self._actions = actions
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
        if name in self._actions:
            return await self.call_tool("action_run", {"id": name, "parameters": arguments})
        for attempt in (1, 2):
            client = await self._client_or_start()
            try:
                result = await client.call_tool(name, arguments)
                break
            except (ConnectionError, OSError, EOFError) as e:
                if attempt == 2:
                    raise
                log.warning("runtime non raggiungibile (%s): riconnessione", e)
                await self.start()
        if result.structured_content is not None and not result.is_error:
            return False, result.structured_content
        text = "\n".join(getattr(c, "text", "") for c in result.content)
        return bool(result.is_error), text

    async def stop_all(self) -> None:
        try:
            await self.call_tool("exec_stop", {"all": True})
        except Exception:
            log.warning("stop dei comandi sul runtime non riuscito", exc_info=True)
