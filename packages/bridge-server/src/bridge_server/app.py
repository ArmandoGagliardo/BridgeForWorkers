"""API HTTP del Bridge Server, usate dall'interfaccia."""

from __future__ import annotations

import asyncio
import base64
import logging
import socket
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from bridge_gateway import LiteLLMGateway, ModelGateway
from bridge_memory import EventLog
from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from bridge_runtime.remote import MACHINE_HEADER, REJECTED, message_streams
from mcp import Client, StdioServerParameters
from pydantic import BaseModel

from .agents import SOURCE, GoalManager, ToolHost
from .machines import MACHINE_NAME, Pairing
from .tools import ConnectedRuntime, MachineToolHost, McpToolHost

log = logging.getLogger("bridge.server")

MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
STATIC_DIR = Path(__file__).with_name("static")


@dataclass
class ServerConfig:
    data_dir: Path
    runtime: str | StdioServerParameters | None  # runtime di questa macchina (None: solo macchine remote)
    default_model: str | None = None
    api_base: str | None = None
    max_steps: int = 200
    machine_name: str = field(default_factory=lambda: _safe_name(socket.gethostname()))


def _safe_name(name: str) -> str:
    cleaned = "".join(c if c.isalnum() or c in "_.-" else "-" for c in name).strip("-._")[:63]
    return cleaned or "server"


class _Streams:
    """Transport MCP gia' aperto (gli stream di una connessione WebSocket accettata)."""

    def __init__(self, read: Any, write: Any):
        self.streams = (read, write)

    async def __aenter__(self) -> Any:
        return self.streams

    async def __aexit__(self, *exc: Any) -> None:
        return None


class TokenIn(BaseModel):
    label: str = ""


class DirectiveIn(BaseModel):
    text: str


async def _machine_info(runtime: Any, kind: str) -> dict[str, Any]:
    try:
        is_error, env = await runtime.call_tool("env_info", {})
    except Exception:
        is_error, env = True, None
    info: dict[str, Any] = {"kind": kind}
    if not is_error and isinstance(env, dict):
        info.update({k: env.get(k) for k in ("os", "hostname", "os_release", "architecture")})
    return info


def create_app(config: ServerConfig, *, gateway: ModelGateway | None = None, tools: ToolHost | None = None) -> FastAPI:
    state: dict[str, Any] = {"connections": {}}
    pairing = Pairing(config.data_dir / "pairing.json")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.data_dir.mkdir(parents=True, exist_ok=True)
        events = EventLog(config.data_dir / "bridge.db")
        local: McpToolHost | None = None
        if tools is not None:
            host: ToolHost = tools
        else:
            host = MachineToolHost(default=config.machine_name if config.runtime is not None else None)
            if config.runtime is not None:
                local = McpToolHost(config.runtime)
                await local.start()
                host.add(config.machine_name, local, await _machine_info(local, "locale"))
        gw = gateway or LiteLLMGateway(**({"api_base": config.api_base} if config.api_base else {}), num_retries=2, timeout=600)
        manager = GoalManager(events, gw, host, default_model=config.default_model or "", max_steps=config.max_steps)
        state.update(events=events, host=host, manager=manager, local=local)
        resumed = await manager.resume_unfinished()
        if resumed:
            log.info("obiettivi ripresi dopo il riavvio: %s", ", ".join(resumed))
        try:
            yield
        finally:
            await manager.shutdown()
            for ws in list(state["connections"].values()):
                try:
                    await ws.close(code=1001, reason="server in chiusura")
                except Exception:
                    pass
            if local is not None:
                await local.close()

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
            "machine": config.machine_name if config.runtime is not None else None,
            "machines": sorted(host.machines) if isinstance(host, MachineToolHost) else [],
            "last_seq": events().last_seq(),
        }

    # ------------------------------------------------------------------ macchine

    def machine_host() -> MachineToolHost:
        host = state["host"]
        if not isinstance(host, MachineToolHost):
            raise HTTPException(501, "questo server non gestisce macchine remote")
        return host

    @app.get("/api/machines")
    async def list_machines() -> dict[str, Any]:
        _, listed = await machine_host().call_tool("machines_list", {})
        return listed

    @app.post("/api/machines/tokens")
    async def create_token(body: TokenIn) -> dict[str, Any]:
        """Nuovo token di abbinamento: va mostrato una volta sola, il server ne conserva solo l'hash."""
        return pairing.create(body.label.strip())

    @app.get("/api/machines/tokens")
    async def list_tokens() -> list[dict[str, Any]]:
        return pairing.list()

    @app.delete("/api/machines/tokens/{token_id}")
    async def revoke_token(token_id: str) -> dict[str, Any]:
        if not pairing.revoke(token_id):
            raise HTTPException(404, "token inesistente")
        for name, ws in list(state["connections"].items()):
            if getattr(ws, "bridge_token_id", None) == token_id:
                await ws.close(code=REJECTED, reason="token revocato")
        return {"ok": True}

    @app.websocket("/api/machines/connect")
    async def connect_machine(ws: WebSocket) -> None:
        """Un runtime remoto si collega: da qui in poi il server gli parla MCP sullo stesso WebSocket."""
        host = state["host"]
        auth = ws.headers.get("authorization", "")
        token_id = pairing.match(auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else None)
        name = ws.headers.get(MACHINE_HEADER.lower(), "")
        if not isinstance(host, MachineToolHost) or token_id is None:
            await ws.close(code=1008)  # prima dell'accept: il client riceve HTTP 403
            return
        await ws.accept()
        if not MACHINE_NAME.match(name):
            await ws.close(code=REJECTED, reason=f"nome macchina non valido: {name!r}")
            return
        if name == config.machine_name and config.runtime is not None:
            await ws.close(code=REJECTED, reason=f"il nome {name} e' gia' quello del server")
            return
        if (old := state["connections"].get(name)) is not None:  # stessa macchina che si ricollega
            try:
                await old.close(code=1000, reason="sostituita da una nuova connessione")
            except Exception:
                pass
        ws.bridge_token_id = token_id  # type: ignore[attr-defined]
        state["connections"][name] = ws
        closed = asyncio.Event()

        async def receive() -> str:
            try:
                return await ws.receive_text()
            except BaseException:
                closed.set()
                raise

        runtime: ConnectedRuntime | None = None
        try:
            async with message_streams(receive, ws.send_text) as (read, write):
                async with Client(_Streams(read, write)) as client:  # type: ignore[arg-type]
                    runtime = ConnectedRuntime(client)
                    info = await _machine_info(runtime, "remota")
                    host.add(name, runtime, info)
                    events().emit("bridge.machine.connected", {"name": name, "os": info.get("os", ""), "hostname": info.get("hostname", "")},
                                  source=SOURCE, subject=name)
                    log.info("macchina collegata: %s (%s)", name, info.get("os"))
                    await closed.wait()
        except Exception as e:
            log.warning("collegamento con %s terminato: %s", name, e)
        finally:
            if state["connections"].get(name) is ws:
                del state["connections"][name]
            if runtime is not None:
                host.remove(name, runtime)
                events().emit("bridge.machine.disconnected", {"name": name}, source=SOURCE, subject=name)
                log.info("macchina scollegata: %s", name)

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
