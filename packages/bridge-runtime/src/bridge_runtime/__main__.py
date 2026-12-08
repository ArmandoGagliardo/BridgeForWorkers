"""Avvio del runtime.

- ``python -m bridge_runtime --connect ws://server:8780/api/machines/connect --token T``: si collega a un
  Bridge Server (anche dietro NAT: la connessione parte da qui).
- ``python -m bridge_runtime [--transport http|stdio]``: server MCP locale, per client MCP qualsiasi.
- ``python -m bridge_runtime service install --connect URL --token T``: lo installa come servizio
  dell'utente (parte al login), vedi :mod:`bridge_runtime.service`.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
from pathlib import Path

import anyio


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["service"]:
        from .service import main as service_main

        raise SystemExit(service_main(argv[1:]))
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
    parser.add_argument("--connect", metavar="URL", default=os.environ.get("BRIDGE_SERVER"),
                        help="collega questa macchina a un Bridge Server, es. ws://server:8780/api/machines/connect (env BRIDGE_SERVER)")
    parser.add_argument("--token", default=os.environ.get("BRIDGE_TOKEN"), help="token di abbinamento dato dal server (env BRIDGE_TOKEN)")
    parser.add_argument("--name", default=os.environ.get("BRIDGE_MACHINE"), help="nome della macchina (default: hostname)")
    parser.add_argument("--config", type=Path, default=None,
                        help="file JSON con server, token e nome (lo scrive 'service install'); le opzioni esplicite prevalgono")
    parser.add_argument("--log-file", type=Path, default=None, help="scrive il log in questo file (ruotato) invece che su stderr")
    args = parser.parse_args(argv)
    if args.config is not None:
        from .service import load_connection

        try:
            conn = load_connection(args.config)
        except (OSError, ValueError) as e:
            parser.exit(2, f"bridge-runtime: configurazione non valida: {e}\n")
        args.connect = args.connect or conn["server"]
        args.token = args.token or conn["token"]
        args.name = args.name or conn.get("name")
    if args.connect and not args.token:
        parser.error("--connect richiede --token (o BRIDGE_TOKEN)")

    from .server import build_server, default_data_dir, default_workspace, runtime_tools

    workspace = (args.workspace or default_workspace()).expanduser().resolve()
    data_dir = (args.data or default_data_dir()).expanduser().resolve()
    store = args.store.expanduser().resolve() if args.store else None
    server = build_server(runtime_tools(workspace, data_dir, store_root=store))
    if args.connect:
        from .remote import serve_forever

        fmt = "%(asctime)s %(name)s %(levelname)s %(message)s"
        if args.log_file is not None:
            args.log_file.parent.mkdir(parents=True, exist_ok=True)
            handler: logging.Handler = logging.handlers.RotatingFileHandler(
                args.log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter(fmt))
            logging.basicConfig(level=logging.INFO, handlers=[handler])
        else:
            logging.basicConfig(level=logging.INFO, format=fmt)
        try:
            anyio.run(serve_forever, server, args.connect, args.token, args.name)
        except RuntimeError as e:
            logging.getLogger("bridge.runtime").error("%s", e)
            parser.exit(2, f"bridge-runtime: {e}\n")
    elif args.transport == "stdio":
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
