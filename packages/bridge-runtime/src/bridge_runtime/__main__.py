"""Avvio del runtime: ``python -m bridge_runtime [--transport http|stdio] [--host H] [--port P]``."""

from __future__ import annotations

import argparse
from pathlib import Path

import anyio


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="bridge-runtime", description="Execution Runtime del Bridge (server MCP).")
    parser.add_argument("--transport", choices=["http", "stdio"], default="http")
    parser.add_argument("--host", default="127.0.0.1", help="indirizzo di ascolto per http (default: solo locale)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--workspace", type=Path, default=None,
                        help="base dei percorsi relativi e cartella di lavoro dei comandi (default: ~/BridgeWorkspace)")
    parser.add_argument("--data", type=Path, default=None,
                        help="dati del Bridge: eventi, memoria e azioni (default: ~/.bridge)")
    parser.add_argument("--store", type=Path, default=None,
                        help="cartella dell'Action Repository (default: <data>/actions)")
    args = parser.parse_args(argv)

    from .server import build_server, default_data_dir, default_workspace, runtime_tools

    workspace = (args.workspace or default_workspace()).expanduser().resolve()
    data_dir = (args.data or default_data_dir()).expanduser().resolve()
    store = args.store.expanduser().resolve() if args.store else None
    server = build_server(runtime_tools(workspace, data_dir, store_root=store))
    if args.transport == "stdio":
        from mcp.server.stdio import stdio_server

        async def run_stdio() -> None:
            async with stdio_server() as (read, write):
                await server.run(read, write, server.create_initialization_options())

        anyio.run(run_stdio)
    else:
        import uvicorn

        app = server.streamable_http_app(host=args.host)
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
