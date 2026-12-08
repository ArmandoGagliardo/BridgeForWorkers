"""Collegamento MCP ai runtime: uno locale avviato dal server e quelli remoti che si collegano da soli."""

from __future__ import annotations

import asyncio
import copy
import logging
import sys
from pathlib import Path
from typing import Any

from bridge_gateway import mcp_tool_to_function
from mcp import Client, StdioServerParameters

from .agents import ToolHost

log = logging.getLogger("bridge.tools")

MACHINE_ARG = "machine"


def local_runtime(workspace: Path, data_dir: Path) -> StdioServerParameters:
    """Runtime su questa macchina, avviato dal server come processo figlio (stdio)."""
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "bridge_runtime", "--transport", "stdio", "--workspace", str(workspace), "--data", str(data_dir)],
    )


class RuntimeTools(ToolHost):
    """Strumenti di un runtime MCP, piu' le sue azioni registrate offerte come strumenti con il nome del loro id."""

    def __init__(self) -> None:
        self._actions: set[str] = set()

    async def _client(self) -> Client:
        raise NotImplementedError

    async def _raw_call(self, name: str, arguments: dict[str, Any]) -> Any:
        return await (await self._client()).call_tool(name, arguments)

    async def list_tools(self) -> list[dict[str, Any]]:
        client = await self._client()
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
        result = await self._raw_call(name, arguments)
        if result.structured_content is not None and not result.is_error:
            return False, result.structured_content
        text = "\n".join(getattr(c, "text", "") for c in result.content)
        return bool(result.is_error), text

    async def stop_all(self) -> None:
        try:
            await self.call_tool("exec_stop", {"all": True})
        except Exception:
            log.warning("stop dei comandi sul runtime non riuscito", exc_info=True)


class McpToolHost(RuntimeTools):
    """Un runtime MCP raggiunto via URL (Streamable HTTP) o avviato in locale (stdio).

    La connessione vive in un task dedicato, cosi' si apre e si chiude sempre nello
    stesso task qualunque sia il chiamante. Se cade, la chiamata successiva la riapre una volta.
    """

    def __init__(self, target: str | StdioServerParameters):
        super().__init__()
        self.target = target
        self._conn: Client | None = None
        self._task: asyncio.Task | None = None
        self._closing: asyncio.Event | None = None
        self._lock = asyncio.Lock()

    @property
    def description(self) -> str:
        return self.target if isinstance(self.target, str) else "locale (stdio)"

    async def _hold(self, ready: asyncio.Future, closing: asyncio.Event) -> None:
        try:
            async with Client(self.target) as client:
                self._conn = client
                ready.set_result(None)
                await closing.wait()
        except BaseException as e:
            if not ready.done():
                ready.set_exception(e)
            elif not isinstance(e, asyncio.CancelledError):
                log.warning("connessione al runtime terminata: %s", e)
        finally:
            self._conn = None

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
        self._task, self._closing, self._conn = None, None, None

    async def _client(self) -> Client:
        if self._conn is None:
            await self.start()
        assert self._conn is not None
        return self._conn

    async def _raw_call(self, name: str, arguments: dict[str, Any]) -> Any:
        for attempt in (1, 2):
            client = await self._client()
            try:
                return await client.call_tool(name, arguments)
            except (ConnectionError, OSError, EOFError) as e:
                if attempt == 2:
                    raise
                log.warning("runtime non raggiungibile (%s): riconnessione", e)
                await self.start()
        raise AssertionError("non raggiungibile")


class ConnectedRuntime(RuntimeTools):
    """Un runtime remoto che si e' collegato al server: la sessione MCP la tiene aperta chi l'ha accettata."""

    def __init__(self, client: Client):
        super().__init__()
        self.client = client

    async def _client(self) -> Client:
        return self.client


class MachineToolHost(ToolHost):
    """Gli strumenti di tutte le macchine collegate, con un argomento ``machine`` per scegliere dove agire.

    Ogni macchina ha il suo runtime; senza ``machine`` lo strumento agisce sulla macchina di default
    (quella del server se c'e' un runtime locale). Il server aggiunge lo strumento ``machines_list``.
    """

    def __init__(self, default: str | None = None):
        self.machines: dict[str, RuntimeTools] = {}
        self.info: dict[str, dict[str, Any]] = {}
        self.default = default
        self._owners: dict[str, set[str]] = {}  # strumento -> macchine che lo offrono
        self.changed = asyncio.Event()

    # -- registro ---------------------------------------------------------------------------

    def add(self, name: str, runtime: RuntimeTools, info: dict[str, Any] | None = None) -> None:
        self.machines[name] = runtime
        self.info[name] = info or {}
        if self.default is None:
            self.default = name

    def remove(self, name: str, runtime: RuntimeTools | None = None) -> None:
        if runtime is not None and self.machines.get(name) is not runtime:
            return  # nel frattempo si e' ricollegata con una nuova sessione
        self.machines.pop(name, None)
        self.info.pop(name, None)
        if self.default == name:
            self.default = next(iter(self.machines), None)

    def _default(self) -> str:
        if self.default is None or self.default not in self.machines:
            raise LookupError("nessuna macchina collegata")
        return self.default

    # -- ToolHost ---------------------------------------------------------------------------

    async def list_tools(self) -> list[dict[str, Any]]:
        by_name: dict[str, dict[str, Any]] = {}
        owners: dict[str, set[str]] = {}
        for machine, runtime in list(self.machines.items()):
            try:
                tools = await runtime.list_tools()
            except Exception:
                log.warning("strumenti della macchina %s non disponibili", machine, exc_info=True)
                continue
            for t in tools:
                name = t["function"]["name"]
                owners.setdefault(name, set()).add(machine)
                by_name.setdefault(name, t)
        self._owners = owners
        default = self.default
        out = [{"type": "function", "function": {
            "name": "machines_list",
            "description": "List the machines connected to this Bridge, with operating system and the default machine. "
                           "Every other tool takes an optional 'machine' argument to choose where it runs.",
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
        }}]
        for name, tool in by_name.items():
            fn = copy.deepcopy(tool["function"])
            params = fn.setdefault("parameters", {"type": "object", "properties": {}})
            params.setdefault("properties", {})
            available = sorted(owners[name])
            if MACHINE_ARG not in params["properties"]:
                params["properties"][MACHINE_ARG] = {
                    "type": "string", "enum": available,
                    "description": f"Machine to run on (default: {default if default in available else available[0]}).",
                }
            out.append({"type": "function", "function": fn})
        return out

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
        if name == "machines_list":
            return False, {"default": self.default, "machines": [
                {"name": m, "default": m == self.default, **self.info.get(m, {})} for m in sorted(self.machines)
            ]}
        arguments = dict(arguments)
        machine = arguments.pop(MACHINE_ARG, None)
        offering = self._owners.get(name)
        if machine is None:
            try:
                machine = self._default()
            except LookupError as e:
                return True, str(e)
            if offering and machine not in offering:
                machine = sorted(offering)[0]
        runtime = self.machines.get(machine)
        if runtime is None:
            return True, f"macchina sconosciuta o non collegata: {machine}. Collegate: {', '.join(sorted(self.machines)) or 'nessuna'}"
        return await runtime.call_tool(name, arguments)

    async def stop_all(self) -> None:
        await asyncio.gather(*(r.stop_all() for r in list(self.machines.values())), return_exceptions=True)
