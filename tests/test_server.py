"""Bridge Server: ciclo degli obiettivi, direttive, stop, ripresa e API.

Il runtime e' reale (processo stdio con primitive vere). Il modello qui e' uno
script deterministico (ScriptedModel) perche' questi test verificano
l'infrastruttura del ciclo, non le decisioni di un modello: il comportamento con
un modello reale e' coperto da tests/test_e2e_model.py e dai test di accettazione.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psutil
import pytest
import yaml
from bridge_gateway import Completion, ToolCall
from bridge_memory import EventLog
from bridge_server.agents import INTERRUPTED, GoalManager, rebuild_messages
from bridge_server.app import ServerConfig, create_app
from bridge_server.tools import McpToolHost, local_runtime
from conftest import EXAMPLE_ACTION
from fastapi.testclient import TestClient

Step = Callable[[list[dict[str, Any]]], Any]


class ScriptedModel:
    """ModelGateway deterministico: ogni passo riceve i messaggi e restituisce una Completion (anche async)."""

    def __init__(self, steps: list[Step]):
        self.steps = list(steps)
        self.seen: list[list[dict[str, Any]]] = []

    async def complete(self, *, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> Completion:
        self.seen.append(messages)
        if not self.steps:
            return Completion(text="fine (script esaurito)")
        result = self.steps.pop(0)(messages)
        if asyncio.iscoroutine(result):
            result = await result
        return result


def call(name: str, args: dict[str, Any], call_id: str | None = None) -> Step:
    return lambda _m: Completion(text=None, tool_calls=[ToolCall(id=call_id or f"call_{name}_{time.monotonic_ns()}", name=name, arguments=args)])


def say(text: str) -> Step:
    return lambda _m: Completion(text=text)


def py_command(code: str) -> str:
    exe = f'"{sys.executable}"'
    return f'& {exe} -c "{code}"' if sys.platform == "win32" else f'{exe} -c "{code}"'


@pytest.fixture
def paths(tmp_path: Path) -> dict[str, Path]:
    return {"ws": tmp_path / "ws", "data": tmp_path / "data"}


async def wait_status(manager: GoalManager, goal_id: str, statuses: set[str], timeout: float = 60) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        g = manager.goal(goal_id)
        if g and g.status in statuses and not manager.is_running(goal_id):
            return g.status
        await asyncio.sleep(0.05)
    raise TimeoutError(f"obiettivo {goal_id}: stato {manager.goal(goal_id).status}")


async def test_goal_runs_real_tools_and_completes(paths) -> None:
    host = McpToolHost(local_runtime(paths["ws"], paths["data"]))
    model = ScriptedModel([
        call("env_info", {}),
        call("fs_write", {"path": "goals/risultato.txt", "content": "fatto"}),
        say("Ho scritto il file."),
    ])
    events = EventLog(paths["data"] / "bridge.db")
    manager = GoalManager(events, model, host, default_model="scripted")
    try:
        goal_id = await manager.create_goal("Scrivi un file di prova")
        assert await wait_status(manager, goal_id, {"completed"}) == "completed"
    finally:
        await manager.shutdown()
        await host.close()

    assert (paths["ws"] / "goals" / "risultato.txt").read_text() == "fatto"
    assert (paths["ws"] / "goals" / goal_id).is_dir(), "la cartella di lavoro dell'obiettivo deve esistere"
    types = [e["type"] for e in events.read(subject=goal_id)]
    assert types.count("bridge.tool.called") == 2 and types.count("bridge.tool.completed") == 2
    assert manager.goal(goal_id).summary == "Ho scritto il file."
    # il modello ha ricevuto il risultato reale di env_info
    env_result = json.loads(model.seen[1][-1]["content"])
    assert env_result["os"] in ("windows", "linux", "macos")
    assert "Goal id: " + goal_id in model.seen[0][0]["content"]


async def test_tool_errors_reach_the_model(paths) -> None:
    host = McpToolHost(local_runtime(paths["ws"], paths["data"]))
    model = ScriptedModel([call("fs_read", {"path": "non/esiste.txt"}), call("strumento_inventato", {}), say("ok")])
    manager = GoalManager(EventLog(paths["data"] / "bridge.db"), model, host, default_model="scripted")
    try:
        goal_id = await manager.create_goal("Leggi un file che non c'e'")
        await wait_status(manager, goal_id, {"completed"})
    finally:
        await manager.shutdown()
        await host.close()
    assert model.seen[1][-1]["content"].startswith("ERRORE:")
    assert "sconosciuto" in model.seen[2][-1]["content"]


async def test_directive_during_execution_is_seen_next_step(paths) -> None:
    host = McpToolHost(local_runtime(paths["ws"], paths["data"]))
    gate = asyncio.Event()

    async def wait_for_gate(_m):
        await gate.wait()
        return Completion(text=None, tool_calls=[ToolCall(id="c1", name="env_info", arguments={})])

    model = ScriptedModel([wait_for_gate, say("Ricevuta la direttiva")])
    manager = GoalManager(EventLog(paths["data"] / "bridge.db"), model, host, default_model="scripted")
    try:
        goal_id = await manager.create_goal("Lavoro lungo")
        while not model.seen:
            await asyncio.sleep(0.02)
        await manager.add_directive(goal_id, "usa solo file CSV")
        gate.set()
        await wait_status(manager, goal_id, {"completed"})
    finally:
        await manager.shutdown()
        await host.close()
    contents = [m.get("content") or "" for m in model.seen[1]]
    assert any("usa solo file CSV" in c for c in contents)


async def test_directive_reopens_completed_goal(paths) -> None:
    host = McpToolHost(local_runtime(paths["ws"], paths["data"]))
    model = ScriptedModel([say("Finito"), say("Fatto anche questo")])
    manager = GoalManager(EventLog(paths["data"] / "bridge.db"), model, host, default_model="scripted")
    try:
        goal_id = await manager.create_goal("Primo compito")
        await wait_status(manager, goal_id, {"completed"})
        await manager.add_directive(goal_id, "aggiungi un riepilogo")
        await asyncio.sleep(0.05)
        await wait_status(manager, goal_id, {"completed"})
    finally:
        await manager.shutdown()
        await host.close()
    assert manager.goal(goal_id).summary == "Fatto anche questo"
    assert [m["role"] for m in model.seen[1]][-3:] == ["user", "assistant", "user"]


async def test_stop_kills_running_command(paths) -> None:
    host = McpToolHost(local_runtime(paths["ws"], paths["data"]))
    pid_file = paths["ws"] / "pid.txt"
    code = f"import os, time, pathlib; pathlib.Path(r'{pid_file}').write_text(str(os.getpid())); time.sleep(120)"
    model = ScriptedModel([call("exec_run", {"command": py_command(code), "timeout_seconds": 120})])
    manager = GoalManager(EventLog(paths["data"] / "bridge.db"), model, host, default_model="scripted")
    try:
        goal_id = await manager.create_goal("Comando lunghissimo")
        deadline = time.monotonic() + 30
        while not pid_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        pid = int(pid_file.read_text())
        started = time.monotonic()
        await manager.stop_goal(goal_id)
        assert manager.goal(goal_id).status == "stopped"
        assert time.monotonic() - started < 15
        for _ in range(100):
            if not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail(f"il processo {pid} e' ancora vivo dopo lo stop")
    finally:
        await manager.shutdown()
        await host.close()


async def test_resume_after_restart_does_not_repeat_completed_steps(paths) -> None:
    events_path = paths["data"] / "bridge.db"
    host = McpToolHost(local_runtime(paths["ws"], paths["data"]))
    blocked = asyncio.Event()

    async def hang(_m):
        blocked.set()
        await asyncio.sleep(3600)

    first = ScriptedModel([call("fs_write", {"path": "passo1.txt", "content": "uno"}, "c1"), hang])
    manager = GoalManager(EventLog(events_path), first, host, default_model="scripted")
    goal_id = await manager.create_goal("Due passi")
    await asyncio.wait_for(blocked.wait(), 30)
    await manager.shutdown()  # come un riavvio: lo stato resta 'running'
    await host.close()
    assert manager.goal(goal_id).status == "running"

    host2 = McpToolHost(local_runtime(paths["ws"], paths["data"]))
    second = ScriptedModel([call("fs_write", {"path": "passo2.txt", "content": "due"}, "c2"), say("Ripreso e completato")])
    manager2 = GoalManager(EventLog(events_path), second, host2, default_model="scripted")
    try:
        assert await manager2.resume_unfinished() == [goal_id]
        await wait_status(manager2, goal_id, {"completed"})
    finally:
        await manager2.shutdown()
        await host2.close()

    history = second.seen[0]
    assert any(m.get("tool_call_id") == "c1" for m in history), "il risultato del passo 1 deve essere nella cronologia"
    called = [e["data"]["call_id"] for e in EventLog(events_path).read(subject=goal_id, types=["bridge.tool.called"])]
    assert called == ["c1", "c2"]
    assert (paths["ws"] / "passo1.txt").read_text() == "uno" and (paths["ws"] / "passo2.txt").read_text() == "due"


async def test_registered_actions_are_offered_as_tools(paths) -> None:
    host = McpToolHost(local_runtime(paths["ws"], paths["data"]))
    (paths["ws"] / "note.txt").parent.mkdir(parents=True, exist_ok=True)
    (paths["ws"] / "note.txt").write_text("alfa beta beta\n", encoding="utf-8")
    model = ScriptedModel([call("text_word_count", {"path": "note.txt", "top": 1}), say("contate")])
    manager = GoalManager(EventLog(paths["data"] / "bridge.db"), model, host, default_model="scripted")
    try:
        before = {t["function"]["name"] for t in await host.list_tools()}
        assert "text_word_count" not in before and "action_list" in before
        manifest = yaml.safe_load((EXAMPLE_ACTION / "action.yaml").read_text(encoding="utf-8"))
        files = {p.name: p.read_text(encoding="utf-8") for p in EXAMPLE_ACTION.iterdir() if p.suffix == ".py"}
        for name, args in (("action_create", {"manifest": manifest, "files": files}),
                           ("action_test", {"id": "text_word_count", "version": "1.0.0"}),
                           ("action_register", {"id": "text_word_count", "version": "1.0.0"})):
            is_error, result = await host.call_tool(name, args)
            assert not is_error, result

        goal_id = await manager.create_goal("Conta le parole di note.txt")
        await wait_status(manager, goal_id, {"completed"})
    finally:
        await manager.shutdown()
        await host.close()

    done = EventLog(paths["data"] / "bridge.db").read(subject=goal_id, types=["bridge.tool.completed"])
    assert done[0]["data"]["tool"] == "text_word_count" and not done[0]["data"]["is_error"], done[0]
    assert done[0]["data"]["result"]["result"]["most_common"] == [{"word": "beta", "count": 2}]


def test_rebuild_marks_interrupted_calls() -> None:
    def ev(t: str, d: dict) -> dict:
        return {"type": t, "data": d}

    messages = rebuild_messages([
        ev("bridge.goal.created", {"goal_id": "g", "text": "obiettivo"}),
        ev("bridge.agent.message", {"agent_id": "a", "role": "assistant", "content": ""}),
        ev("bridge.tool.called", {"call_id": "x", "tool": "exec_run", "arguments": {"command": "lungo"}}),
    ], "sistema")
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool"]
    assert messages[2]["tool_calls"][0]["function"]["name"] == "exec_run"
    assert messages[3] == {"role": "tool", "tool_call_id": "x", "content": INTERRUPTED}


# --------------------------------------------------------------------------- API


def test_http_api_goal_with_attachment(paths) -> None:
    model = ScriptedModel([call("fs_list", {"path": "goals"}), say("Ho visto l'allegato")])
    config = ServerConfig(data_dir=paths["data"], runtime=local_runtime(paths["ws"], paths["data"]), default_model="scripted")
    with TestClient(create_app(config, gateway=model)) as client:
        assert client.get("/api/health").json() == {"ok": True}
        r = client.post("/api/goals", data={"text": "Analizza il file"}, files=[("files", ("dati.csv", b"a,b\n1,2\n", "text/csv"))])
        assert r.status_code == 200, r.text
        goal_id = r.json()["goal_id"]
        assert Path(r.json()["attachments"][0]).read_bytes() == b"a,b\n1,2\n"

        deadline = time.monotonic() + 30
        while client.get(f"/api/goals/{goal_id}").json()["status"] != "completed":
            assert time.monotonic() < deadline
            time.sleep(0.05)
        goal = client.get(f"/api/goals/{goal_id}").json()
        assert goal["summary"] == "Ho visto l'allegato"
        assert "dati.csv" in model.seen[0][1]["content"]
        assert [g["goal_id"] for g in client.get("/api/goals").json()] == [goal_id]

        evs = client.get("/api/events", params={"goal_id": goal_id}).json()
        assert evs[0]["type"] == "bridge.goal.created"
        with client.websocket_connect(f"/api/events/stream?after={evs[0]['seq'] - 1}") as ws:
            assert ws.receive_json()["seq"] == evs[0]["seq"]

        assert client.post(f"/api/goals/{goal_id}/directives", json={"text": ""}).status_code == 400
        assert client.post("/api/goals/nonesiste/stop").status_code == 404
        assert client.post("/api/stop").json() == {"ok": True}
        assert client.get("/api/actions").json() == []


def test_http_api_requires_a_model(paths) -> None:
    config = ServerConfig(data_dir=paths["data"], runtime=local_runtime(paths["ws"], paths["data"]))
    with TestClient(create_app(config, gateway=ScriptedModel([]))) as client:
        r = client.post("/api/goals", data={"text": "x"})
        assert r.status_code == 400 and "modello" in r.json()["detail"]


def test_web_interface_is_served(paths) -> None:
    import websockets  # noqa: F401  uvicorn ha bisogno di una libreria WebSocket per /api/events/stream

    config = ServerConfig(data_dir=paths["data"], runtime=local_runtime(paths["ws"], paths["data"]), default_model="scripted")
    with TestClient(create_app(config, gateway=ScriptedModel([]))) as client:
        page = client.get("/")
        assert page.status_code == 200 and "/assets/app.js" in page.text
        for asset in ("app.js", "style.css"):
            assert client.get(f"/assets/{asset}").status_code == 200
        assert client.get("/api/config").json()["last_seq"] == 0
