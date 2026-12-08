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
#: Strumenti del repository condiviso: agiscono sempre sulla macchina che lo custodisce.
REPOSITORY_TOOLS = {"action_search", "action_list", "action_get", "action_create", "action_register"}
#: Strumenti interni con cui il server sincronizza le azioni tra le macchine: gli agenti non li vedono.
INTERNAL_TOOLS = {"action_export", "action_install", "action_record"}
#: Strumenti offerti dal server stesso, non da un runtime.
SERVER_TOOLS = {"machines_list", "fs_transfer"}
#: Byte letti e scritti per volta quando un file passa da una macchina all'altra.
TRANSFER_CHUNK = 4 * 1024 * 1024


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
        self.expose_actions = True  # in MachineToolHost le azioni le offre il repository condiviso

    async def _client(self) -> Client:
        raise NotImplementedError

    async def _raw_call(self, name: str, arguments: dict[str, Any]) -> Any:
        return await (await self._client()).call_tool(name, arguments)

    async def list_tools(self) -> list[dict[str, Any]]:
        client = await self._client()
        tools = [mcp_tool_to_function(t) for t in (await client.list_tools()).tools]
        names = {t["function"]["name"] for t in tools}
        actions: set[str] = set()
        if self.expose_actions and "action_list" in names:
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
    (quella del server se c'e' un runtime locale). Il repository delle azioni e' uno solo, sulla macchina
    ``repository``: le azioni si cercano, creano e registrano li', e quando servono altrove il server ne
    installa una copia sulla macchina che le esegue; le verifiche fatte altrove tornano nel repository.
    Il server aggiunge gli strumenti ``machines_list`` e ``fs_transfer`` (copia di file e cartelle
    tra macchine, a pezzi, passando per il server: funziona anche se le macchine non si vedono tra loro).
    """

    def __init__(self, default: str | None = None, repository: str | None = None):
        self.machines: dict[str, RuntimeTools] = {}
        self.info: dict[str, dict[str, Any]] = {}
        self.default = default
        self._repository = repository
        self._owners: dict[str, set[str]] = {}  # strumento -> macchine che lo offrono
        self._actions: set[str] = set()  # azioni registrate offerte come strumenti

    # -- registro ---------------------------------------------------------------------------

    def add(self, name: str, runtime: RuntimeTools, info: dict[str, Any] | None = None) -> None:
        runtime.expose_actions = False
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

    @property
    def repository(self) -> str | None:
        """Macchina che custodisce il repository delle azioni: quella indicata, altrimenti quella di default."""
        if self._repository is not None and self._repository in self.machines:
            return self._repository
        return self.default if self.default in self.machines else None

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
                if name in INTERNAL_TOOLS:
                    continue
                owners.setdefault(name, set()).add(machine)
                by_name.setdefault(name, t)

        actions: dict[str, dict[str, Any]] = {}
        if (repo := self.repository) is not None and "action_list" in by_name:
            is_error, listed = await self.machines[repo].call_tool("action_list", {})
            for a in [] if is_error else listed["actions"]:
                if a["id"] not in by_name and a["id"] not in SERVER_TOOLS:  # un'azione non nasconde mai uno strumento
                    actions[a["id"]] = a
        self._owners, self._actions = owners, set(actions)

        default = self.default
        everywhere = sorted(self.machines)
        out = [{"type": "function", "function": {
            "name": "machines_list",
            "description": "List the machines connected to this Bridge, with operating system and the default machine. "
                           "Every other tool takes an optional 'machine' argument to choose where it runs; "
                           "the action repository is shared by all machines.",
            "parameters": {"type": "object", "additionalProperties": False, "properties": {}},
        }}]
        if everywhere:
            machine_enum = {"type": "string", "enum": everywhere}
            out.append({"type": "function", "function": {
                "name": "fs_transfer",
                "description": "Copy a file or a folder (with everything inside) from one machine to another, "
                               "or within the same machine. Use it to move inputs to the machine that does the work "
                               "and to bring results back. Relative paths resolve against each machine's workspace; "
                               "the copy of a folder is created at destination_path. Binary files are fine.",
                "parameters": {"type": "object", "additionalProperties": False,
                               "required": ["source_path", "destination_path"], "properties": {
                    "source_machine": {**machine_enum, "description": f"Machine to copy from (default: {default})."},
                    "source_path": {"type": "string", "description": "File or folder to copy."},
                    "destination_machine": {**machine_enum, "description": f"Machine to copy to (default: {default})."},
                    "destination_path": {"type": "string", "description": "Path of the copy on the destination machine."},
                    "overwrite": {"type": "boolean", "default": False,
                                  "description": "Replace files that already exist at the destination."},
                }},
            }})
        for name, tool in by_name.items():
            fn = copy.deepcopy(tool["function"])
            if name not in REPOSITORY_TOOLS:
                self._add_machine_arg(fn, sorted(owners[name]), default)
            out.append({"type": "function", "function": fn})
        for a in actions.values():
            fn = {"name": a["id"], "description": f"Registered action {a['id']} {a['version']}: {a['description']}",
                  "parameters": copy.deepcopy(a["parameters"])}
            self._add_machine_arg(fn, everywhere, default)
            out.append({"type": "function", "function": fn})
        return out

    @staticmethod
    def _add_machine_arg(fn: dict[str, Any], available: list[str], default: str | None) -> None:
        params = fn.setdefault("parameters", {"type": "object", "properties": {}})
        params.setdefault("properties", {})
        if MACHINE_ARG not in params["properties"] and available:
            params["properties"][MACHINE_ARG] = {
                "type": "string", "enum": available,
                "description": f"Machine to run on (default: {default if default in available else available[0]}).",
            }

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
        if name == "machines_list":
            return False, {"default": self.default, "repository": self.repository, "machines": [
                {"name": m, "default": m == self.default, **self.info.get(m, {})} for m in sorted(self.machines)
            ]}
        if name == "fs_transfer":
            return await self._transfer(arguments)
        if name in INTERNAL_TOOLS:
            return True, f"strumento sconosciuto: {name}"
        arguments = dict(arguments)
        machine = arguments.pop(MACHINE_ARG, None)
        if name in self._actions:  # azione registrata chiamata come strumento
            name, arguments = "action_run", {"id": name, "parameters": arguments}
        if name in REPOSITORY_TOOLS:
            machine = self.repository
            if machine is None:
                return True, "nessuna macchina collegata"
        elif machine is None:
            try:
                machine = self._default()
            except LookupError as e:
                return True, str(e)
            offering = self._owners.get(name)
            if offering and machine not in offering:
                machine = sorted(offering)[0]
        runtime = self.machines.get(machine)
        if runtime is None:
            return True, f"macchina sconosciuta o non collegata: {machine}. Collegate: {', '.join(sorted(self.machines)) or 'nessuna'}"
        if name in ("action_run", "action_test") and machine != self.repository and self.repository is not None:
            return await self._run_elsewhere(name, arguments, machine, runtime)
        return await runtime.call_tool(name, arguments)

    async def _run_elsewhere(self, name: str, arguments: dict[str, Any], machine: str, runtime: RuntimeTools) -> tuple[bool, Any]:
        """Esegue o verifica un'azione del repository su un'altra macchina, installandone prima una copia."""
        repo = self.machines[self.repository]  # type: ignore[index]
        is_error, version = await self._install(repo, runtime, arguments["id"], arguments.get("version"), set())
        if is_error:
            return True, version
        arguments = {**arguments, "version": version}
        is_error, result = await runtime.call_tool(name, arguments)
        if name == "action_test" and not is_error:
            recorded_error, recorded = await repo.call_tool("action_record", {
                "id": result["id"], "version": result["version"], "verification": {
                    "machine_id": result["machine_id"], "os": result["os"], "passed": result["passed"],
                    "exit_code": result["exit_code"], "output": result["output"]}})
            if recorded_error:
                log.warning("verifica di %s %s su %s non registrata nel repository: %s", result["id"], result["version"], machine, recorded)
        return is_error, result

    async def _install(self, repo: RuntimeTools, target: RuntimeTools, action_id: str, version: str | None,
                       seen: set[str]) -> tuple[bool, Any]:
        """Installa sulla macchina di destinazione la versione richiesta e, ricorsivamente, le azioni da cui dipende."""
        args = {"id": action_id} | ({"version": version} if version else {})
        is_error, package = await repo.call_tool("action_export", args)
        if is_error:
            return True, package
        seen.add(action_id)
        for dep in package["manifest"].get("dependencies", {}).get("actions", []):
            if dep["id"] not in seen:
                dep_error, dep_result = await self._install(repo, target, dep["id"], None, seen)
                if dep_error:
                    return True, f"dipendenza {dep['id']}: {dep_result}"
        is_error, installed = await target.call_tool("action_install", {
            "manifest": package["manifest"], "files": package["files"], "status": package["status"]})
        if is_error:
            return True, installed
        return False, package["version"]

    # -- trasferimento di file --------------------------------------------------------------

    async def _transfer(self, arguments: dict[str, Any]) -> tuple[bool, Any]:
        """Copia un file o una cartella tra due macchine leggendo e scrivendo a pezzi in base64."""
        try:
            src_name = arguments.get("source_machine") or self._default()
            dst_name = arguments.get("destination_machine") or self._default()
        except LookupError as e:
            return True, str(e)
        src, dst = self.machines.get(src_name), self.machines.get(dst_name)
        if src is None or dst is None:
            missing = src_name if src is None else dst_name
            return True, f"macchina sconosciuta o non collegata: {missing}. Collegate: {', '.join(sorted(self.machines)) or 'nessuna'}"
        source, destination = arguments["source_path"], arguments["destination_path"]
        overwrite = bool(arguments.get("overwrite", False))

        is_dir, listing = await src.call_tool("fs_list", {"path": source, "recursive": True, "max_entries": 100_000})
        if is_dir:  # fs_list rifiuta i file: e' un file singolo (o non esiste, e lo dira' fs_read)
            pairs = [(source, destination)]
        else:
            if listing["truncated"]:
                return True, f"la cartella {listing['path']} contiene troppi elementi per un solo trasferimento"
            root = listing["path"].rstrip("/\\")
            pairs = []
            for entry in listing["entries"]:
                if entry["type"] != "file":
                    continue
                rel = entry["path"][len(root):].lstrip("/\\").replace("\\", "/")
                pairs.append((entry["path"], destination.rstrip("/\\") + "/" + rel))

        copied, total = [], 0
        for from_path, to_path in pairs:
            is_error, result = await self._copy_file(src, from_path, dst, to_path, overwrite)
            if is_error:
                return True, {"error": result, "copied": copied, "bytes": total} if copied else result
            copied.append(result["path"])
            total += result["size_bytes"]
        return False, {"source_machine": src_name, "destination_machine": dst_name,
                       "files": copied, "file_count": len(copied), "bytes": total}

    @staticmethod
    async def _copy_file(src: RuntimeTools, from_path: str, dst: RuntimeTools, to_path: str,
                         overwrite: bool) -> tuple[bool, Any]:
        part = to_path + ".bridge-part"
        offset, first = 0, True
        while True:
            is_error, chunk = await src.call_tool("fs_read", {"path": from_path, "encoding": "base64",
                                                              "offset": offset, "limit": TRANSFER_CHUNK})
            if is_error:
                return True, f"lettura di {from_path}: {chunk}"
            is_error, written = await dst.call_tool("fs_write", {"path": part, "encoding": "base64",
                                                                 "content": chunk["content"], "append": not first})
            if is_error:
                return True, f"scrittura di {to_path}: {written}"
            first = False
            offset += chunk["bytes_read"]
            if chunk["eof"] or chunk["bytes_read"] == 0:
                break
        is_error, moved = await dst.call_tool("fs_move", {"source": part, "destination": to_path, "overwrite": overwrite})
        if is_error:
            await dst.call_tool("fs_delete", {"path": part})
            return True, f"{to_path}: {moved}"
        return False, {"path": moved["destination"], "size_bytes": written["size_bytes"]}

    async def stop_all(self) -> None:
        await asyncio.gather(*(r.stop_all() for r in list(self.machines.values())), return_exceptions=True)
