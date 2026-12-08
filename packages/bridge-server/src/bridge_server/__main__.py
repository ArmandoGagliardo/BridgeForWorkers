"""Avvio: ``python -m bridge_server --model openai/<modello> [--runtime URL]``."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="bridge-server", description="Bridge Server: obiettivi, agenti e interfaccia.")
    parser.add_argument("--host", default="127.0.0.1", help="indirizzo di ascolto; 0.0.0.0 per accettare macchine remote")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--model", default=os.environ.get("BRIDGE_MODEL"),
                        help="modello di default in formato LiteLLM, es. openai/gpt-4o-mini o ollama_chat/qwen2.5:7b (env BRIDGE_MODEL)")
    parser.add_argument("--api-base", default=os.environ.get("BRIDGE_API_BASE"), help="endpoint del modello, es. http://localhost:11434")
    parser.add_argument("--runtime", default="local",
                        help="'local' avvia un runtime su questa macchina, 'none' usa solo macchine remote collegate, "
                             "altrimenti l'URL MCP di un runtime, es. http://pc:8765/mcp")
    parser.add_argument("--machine-name", default=None, help="nome di questa macchina per gli agenti (default: hostname)")
    parser.add_argument("--data", type=Path, default=Path.home() / ".bridge", help="eventi, memoria e azioni (default ~/.bridge)")
    parser.add_argument("--workspace", type=Path, default=Path.home() / "BridgeWorkspace", help="workspace del runtime locale")
    parser.add_argument("--max-steps", type=int, default=200, help="passi massimi per obiettivo prima di chiedere una direttiva")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    import uvicorn

    from .app import ServerConfig, create_app
    from .tools import local_runtime

    data_dir = args.data.expanduser().resolve()
    if args.runtime == "local":
        runtime = local_runtime(args.workspace.expanduser().resolve(), data_dir)
    else:
        runtime = None if args.runtime == "none" else args.runtime
    config = ServerConfig(data_dir=data_dir, runtime=runtime, default_model=args.model, api_base=args.api_base, max_steps=args.max_steps)
    if args.machine_name:
        config.machine_name = args.machine_name
    uvicorn.run(create_app(config), host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
