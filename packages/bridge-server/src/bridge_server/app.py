"""API HTTP del Bridge Server, usate dall'interfaccia."""

from __future__ import annotations

import asyncio
import base64
import logging
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from bridge_gateway import LiteLLMGateway, ModelGateway
from bridge_memory import EventLog
from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from mcp import StdioServerParameters
from pydantic import BaseModel

from .agents import GoalManager, ToolHost
from .tools import McpToolHost

log = logging.getLogger("bridge.server")

MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
STATIC_DIR = Path(__file__).with_name("static")


@dataclass
class ServerConfig:
    data_dir: Path
    runtime: str | StdioServerParameters
    default_model: str | None = None
    api_base: str | None = None
    max_steps: int = 200


class DirectiveIn(BaseModel):
    text: str


def create_app(config: ServerConfig, *, gateway: ModelGateway | None = None, tools: ToolHost | None = None) -> FastAPI:
    state: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.data_dir.mkdir(parents=True, exist_ok=True)
        events = EventLog(config.data_dir / "bridge.db")
        host = tools or McpToolHost(config.runtime)
        gw = gateway or LiteLLMGateway(**({"api_base": config.api_base} if config.api_base else {}), num_retries=2, timeout=600)
        manager = GoalManager(events, gw, host, default_model=config.default_model or "", max_steps=config.max_steps)
        state.update(events=events, host=host, manager=manager)
        if isinstance(host, McpToolHost):
            await host.start()
        resumed = await manager.resume_unfinished()
        if resumed:
            log.info("obiettivi ripresi dopo il riavvio: %s", ", ".join(resumed))
        try:
            yield
        finally:
            await manager.shutdown()
            if isinstance(host, McpToolHost):
                await host.close()

    app = FastAPI(title="Bridge", lifespan=lifespan)

    def manager() -> GoalManager:
        return state["manager"]

    def events() -> EventLog:
        return state["events"]

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        host = state["host"]
        return {
            "default_model": config.default_model,
            "runtime": host.description if isinstance(host, McpToolHost) else type(host).__name__,
            "last_seq": events().last_seq(),
        }

    @app.post("/api/goals")
    async def create_goal(
        text: str = Form(...),
        model: str | None = Form(None),
        files: list[UploadFile] = File(default_factory=list),
    ) -> dict[str, Any]:
        if not text.strip():
            raise HTTPException(400, "l'obiettivo e' vuoto")
        if not (model or config.default_model):
            raise HTTPException(400, "nessun modello configurato: avvia il server con --model o indica il modello")
        goal_id = GoalManager.new_goal_id()
        saved = []
        for f in files:
            data = await f.read()
            if len(data) > MAX_ATTACHMENT_BYTES:
                raise HTTPException(413, f"{f.filename}: oltre {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB")
            name = Path(f.filename or "allegato").name
            path = f"goals/{goal_id}/attachments/{name}"
            is_error, result = await state["host"].call_tool(
                "fs_write", {"path": path, "content": base64.b64encode(data).decode("ascii"), "encoding": "base64"}
            )
            if is_error:
                raise HTTPException(502, f"impossibile salvare {name} sul runtime: {result}")
            saved.append(result["path"])
        goal_text = text if not saved else text + "\n\nFile allegati dall'utente:\n" + "\n".join(f"- {p}" for p in saved)
        await manager().create_goal(goal_text, model=model or None, attachments=saved or None, goal_id=goal_id)
        return {"goal_id": goal_id, "attachments": saved}

    @app.get("/api/goals")
    async def list_goals() -> list[dict[str, Any]]:
        m = manager()
        return [asdict(g) | {"active": m.is_running(g.goal_id)} for g in m.goals()]

    @app.get("/api/goals/{goal_id}")
    async def get_goal(goal_id: str) -> dict[str, Any]:
        m = manager()
        g = m.goal(goal_id)
        if g is None:
            raise HTTPException(404, "obiettivo inesistente")
        return asdict(g) | {"active": m.is_running(goal_id), "events": events().read(subject=goal_id, limit=1_000_000)}

    @app.post("/api/goals/{goal_id}/directives")
    async def add_directive(goal_id: str, body: DirectiveIn) -> dict[str, Any]:
        if not body.text.strip():
            raise HTTPException(400, "la direttiva e' vuota")
        try:
            await manager().add_directive(goal_id, body.text)
        except KeyError:
            raise HTTPException(404, "obiettivo inesistente") from None
        return {"ok": True}

    @app.post("/api/goals/{goal_id}/stop")
    async def stop_goal(goal_id: str) -> dict[str, Any]:
        try:
            await manager().stop_goal(goal_id)
        except KeyError:
            raise HTTPException(404, "obiettivo inesistente") from None
        return {"ok": True}

    @app.post("/api/stop")
    async def stop_all() -> dict[str, Any]:
        await manager().stop_everything()
        return {"ok": True}

    @app.get("/api/events")
    async def read_events(after: int = 0, goal_id: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        return events().read(after, subject=goal_id, limit=min(limit, 10_000))

    @app.websocket("/api/events/stream")
    async def stream_events(ws: WebSocket, after: int = 0) -> None:
        await ws.accept()
        log_ = events()
        cursor = after
        try:
            while True:
                batch = log_.read(cursor, limit=500)
                for e in batch:
                    await ws.send_json(e)
                    cursor = e["seq"]
                if not batch:
                    await asyncio.to_thread(log_.wait, cursor, 15.0)
        except (WebSocketDisconnect, RuntimeError):
            return

    @app.get("/api/actions")
    async def list_actions() -> list[dict[str, Any]]:
        """Azioni create o registrate, ricostruite dal log eventi (piu' recenti prima)."""
        latest: dict[str, dict[str, Any]] = {}
        for e in events().read(types=["bridge.action.created", "bridge.action.verified", "bridge.action.registered"], limit=1_000_000):
            d = e["data"]
            a = latest.setdefault(d["action_id"], {"id": d["action_id"], "versions": {}, "updated": e["time"]})
            v = a["versions"].setdefault(d["version"], {"version": d["version"], "status": "draft", "verified": None})
            if e["type"] == "bridge.action.registered":
                v["status"] = "registered"
            elif e["type"] == "bridge.action.verified":
                v["verified"] = d["passed"]
            a["updated"] = e["time"]
        out = [{**a, "versions": list(a["versions"].values())} for a in latest.values()]
        return sorted(out, key=lambda a: a["updated"], reverse=True)

    @app.get("/api/actions/{action_id}")
    async def get_action(action_id: str, version: str | None = None) -> Any:
        args: dict[str, Any] = {"id": action_id}
        if version:
            args["version"] = version
        is_error, result = await state["host"].call_tool("action_get", args)
        if is_error:
            raise HTTPException(404, str(result))
        return result

    if STATIC_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=STATIC_DIR), name="assets")

        @app.get("/")
        async def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html")

    return app
