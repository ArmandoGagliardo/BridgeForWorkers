"""Avvio del runtime: ``python -m bridge_runtime [--transport http|stdio] [--host H] [--port P]``."""

from __future__ import annotations

import argparse

import anyio


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="bridge-runtime", description="Execution Runtime del Bridge (server MCP).")
    parser.add_argument("--transport", choices=["http", "stdio"], default="http")
    parser.add_argument("--host", default="127.0.0.1", help="indirizzo di ascolto per http (default: solo locale)")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)

    from .server import build_server

    server = build_server()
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
