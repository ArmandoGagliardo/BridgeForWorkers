"""CLI: ``python -m bridge_actions --store DIR run ID --params JSON [--version V]``.

Serve anche alla composizione: un'azione ne chiama un'altra con
``"$BRIDGE_PYTHON" -m bridge_actions --store "$BRIDGE_ACTIONS_STORE" run altra_azione --params '{...}'``
e legge il risultato JSON da stdout.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from bridge_contracts import ContractViolation

from .engine import ActionEngine
from .store import ActionError, ActionStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bridge-actions")
    parser.add_argument("--store", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("id")
    run.add_argument("--params", default="{}")
    run.add_argument("--version")
    run.add_argument("--timeout", type=float, default=600)
    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)

    engine = ActionEngine(ActionStore(args.store))
    try:
        if args.command == "run":
            out = engine.run(args.id, json.loads(args.params), args.version, args.timeout)["result"]
        else:
            out = engine.search(args.query, args.limit)
    except (ActionError, ContractViolation, json.JSONDecodeError) as e:
        print(str(e), file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
