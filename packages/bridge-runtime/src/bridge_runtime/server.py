"""Server MCP del runtime.

Schemi di input e output vengono dal catalogo in bridge_contracts, non dalle firme
Python: il catalogo e' il contratto, e il server rifiuta di partire se espone uno
strumento che il catalogo non conosce.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import anyio.to_thread
from bridge_actions import ActionEngine, ActionStore, action_tools
from bridge_contracts import tools_up_to_phase
from bridge_memory import EventLog, MemoryStore, memory_tools
from jsonschema import Draft202012Validator
from mcp import types
from mcp.server.lowlevel import Server

from . import __version__, discovery, files
from .execution import ExecRegistry
from .sysinfo import collect_env_info

ToolImpl = Callable[[dict[str, Any]], dict[str, Any]]

# Fase della roadmap implementata da questo runtime.
RUNTIME_PHASE = 2


def default_workspace() -> Path:
    return Path.home() / "BridgeWorkspace"


def default_data_dir() -> Path:
    return Path.home() / ".bridge"


def runtime_tools(
    workspace: Path,
    data_dir: Path,
    execs: ExecRegistry | None = None,
    *,
    store_root: Path | None = None,
    events: EventLog | None = None,
) -> dict[str, ToolImpl]:
    """Tutti gli strumenti del runtime: primitive della macchina, azioni e memoria.

    ``data_dir`` contiene bridge.db (eventi e memoria) e, salvo ``store_root``, l'Action Repository.
    """
    execs = execs or ExecRegistry()
    data_dir.mkdir(parents=True, exist_ok=True)
    events = events or EventLog(data_dir / "bridge.db")
    workspace.mkdir(parents=True, exist_ok=True)
    engine = ActionEngine(
        ActionStore(store_root or data_dir / "actions"), execs.as_command_runner(workspace), on_event=events.append, workdir=workspace
    )
    memory = MemoryStore(data_dir / "bridge.db")
    return {**machine_tools(workspace, execs), **action_tools(engine), **memory_tools(memory)}


def machine_tools(workspace: Path, execs: ExecRegistry) -> dict[str, ToolImpl]:
    """Primitive della macchina. ``workspace`` e' la base dei percorsi relativi."""
    workspace.mkdir(parents=True, exist_ok=True)

    def exec_stop(args: dict[str, Any]) -> dict[str, Any]:
        if args.get("all"):
            return {"stopped": execs.stop_all()}
        result = execs.stop(args["exec_id"])
        return {"stopped": [result["exec_id"]] if result["stopped"] else []}

    return {
        "env_info": lambda _args: collect_env_info(),
        "apps_list": discovery.apps_list,
        "exec_run": lambda args: execs.run(args, workspace),
        "exec_stop": exec_stop,
        "fs_read": lambda args: files.fs_read(args, workspace),
        "fs_write": lambda args: files.fs_write(args, workspace),
        "fs_list": lambda args: files.fs_list(args, workspace),
        "fs_move": lambda args: files.fs_move(args, workspace),
        "fs_delete": lambda args: files.fs_delete(args, workspace),
        "proc_list": files.proc_list,
        "proc_kill": files.proc_kill,
    }


class _BoundTool:
    def __init__(self, spec: dict[str, Any], impl: ToolImpl):
        self.spec = spec
        self.impl = impl
        self.input_validator = Draft202012Validator(spec["input_schema"])
        self.output_validator = Draft202012Validator(spec["output_schema"]) if "output_schema" in spec else None

    def as_mcp(self) -> types.Tool:
        return types.Tool(
            name=self.spec["name"],
            description=self.spec["description"],
            input_schema=self.spec["input_schema"],
            output_schema=self.spec.get("output_schema"),
        )


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)], is_error=True)


def bind_tools(impls: Mapping[str, ToolImpl], phase: int = RUNTIME_PHASE) -> dict[str, _BoundTool]:
    catalog = tools_up_to_phase(phase)
    unknown = sorted(set(impls) - set(catalog))
    if unknown:
        raise ValueError(f"strumenti assenti dal catalogo fino alla fase {phase}: {', '.join(unknown)}")
    return {name: _BoundTool(catalog[name], impl) for name, impl in impls.items()}


def build_server(impls: Mapping[str, ToolImpl] | None = None, phase: int = RUNTIME_PHASE) -> Server[Any]:
    if impls is None:
        impls = runtime_tools(default_workspace(), default_data_dir())
    tools = bind_tools(impls, phase)

    async def on_list_tools(_ctx: Any, _params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[t.as_mcp() for t in tools.values()])

    async def on_call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        tool = tools.get(params.name)
        if tool is None:
            return _error(f"strumento sconosciuto: {params.name}")
        arguments = dict(params.arguments or {})
        problems = [f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}" for e in tool.input_validator.iter_errors(arguments)]
        if problems:
            return _error("argomenti non validi:\n" + "\n".join(problems))
        try:
            result = await anyio.to_thread.run_sync(tool.impl, arguments)
        except Exception as e:  # l'errore torna all'agente come risultato, non chiude il server
            return _error(f"{type(e).__name__}: {e}")
        if tool.output_validator is not None:
            problems = [e.message for e in tool.output_validator.iter_errors(result)]
            if problems:
                return _error(f"il runtime ha prodotto un output fuori contratto per {params.name}: {problems[0]}")
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            structured_content=result,
        )

    return Server(
        "bridge-runtime",
        version=__version__,
        instructions="Primitives of this machine. Call env_info first to learn the operating system; relative paths resolve against the runtime workspace.",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )
