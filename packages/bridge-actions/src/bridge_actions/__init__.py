"""Dynamic Action Engine e Action Repository del Bridge."""

from .engine import ActionEngine, CommandRunner, subprocess_runner
from .store import ActionError, ActionStore, Embedder

__all__ = ["ActionEngine", "ActionError", "ActionStore", "CommandRunner", "Embedder", "action_tools", "subprocess_runner"]


def action_tools(engine: ActionEngine) -> dict:
    """Implementazioni degli strumenti action_* del catalogo, pronte per il runtime MCP."""
    return {
        "action_search": lambda a: engine.search(a["query"], a.get("limit", 10), a.get("include_drafts", False)),
        "action_list": lambda a: engine.list_registered(),
        "action_export": lambda a: engine.export(a["id"], a.get("version")),
        "action_install": lambda a: engine.install(a["manifest"], a["files"], a["status"]),
        "action_record": lambda a: engine.record(a["id"], a["version"], a["verification"]),
        "action_get": lambda a: engine.get(a["id"], a.get("version")),
        "action_create": lambda a: engine.create(a["manifest"], a["files"]),
        "action_test": lambda a: engine.test(a["id"], a["version"]),
        "action_register": lambda a: engine.register(a["id"], a["version"]),
        "action_run": lambda a: engine.run(a["id"], a["parameters"], a.get("version"), a.get("timeout_seconds", 600)),
    }
