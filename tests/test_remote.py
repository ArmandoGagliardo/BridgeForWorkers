"""Fase 2.1: macchine remote collegate al server con un WebSocket in uscita e un token di abbinamento.

Tutto e' reale: il server gira su una porta TCP (uvicorn), ogni "macchina remota" e' un processo
runtime separato con il suo workspace, che si collega con ``python -m bridge_runtime --connect``.
Il modello e' lo ScriptedModel dei test del server: qui si verifica l'infrastruttura, non le decisioni.
"""

from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from bridge_server.app import ServerConfig, create_app
from bridge_server.tools import local_runtime
from test_server import ScriptedModel, call, say


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveServer:
    def __init__(self, root: Path, model: Any, *, local: bool = True, model_name: str = "scripted", max_steps: int = 200):
        self.root = root
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.ws_url = f"ws://127.0.0.1:{self.port}/api/machines/connect"
        self.config = ServerConfig(
            data_dir=root / "server-data",
            runtime=local_runtime(root / "server-ws", root / "server-data") if local else None,
            default_model=model_name, machine_name="server", max_steps=max_steps,
        )
        self.server = uvicorn.Server(uvicorn.Config(create_app(self.config, gateway=model), host="127.0.0.1", port=self.port, log_level="warning"))
        self.http = httpx.AsyncClient(base_url=self.base, timeout=30)
        self.runtimes: list[subprocess.Popen] = []

    async def __aenter__(self) -> LiveServer:
        self.task = asyncio.create_task(self.server.serve())
        deadline = time.monotonic() + 30
        while not self.server.started:
            assert time.monotonic() < deadline, "il server non e' partito"
            assert not self.task.done(), self.task.exception() if self.task.done() else None
            await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        for p in self.runtimes:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
        await self.http.aclose()
        self.server.should_exit = True
        await asyncio.wait_for(self.task, 30)

    def start_runtime(self, name: str, token: str, env: dict[str, str] | None = None) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-m", "bridge_runtime", "--connect", self.ws_url, "--token", token, "--name", name,
             "--workspace", str(self.root / f"{name}-ws"), "--data", str(self.root / f"{name}-data")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
        )
        self.runtimes.append(proc)
        return proc

    async def token(self) -> str:
        r = await self.http.post("/api/machines/tokens", json={"label": "test"})
        assert r.status_code == 200, r.text
        return r.json()["token"]

    async def wait_machines(self, expected: set[str], timeout: float = 60) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            listed = (await self.http.get("/api/machines")).json()
            if {m["name"] for m in listed["machines"]} == expected:
                return listed
            for p in self.runtimes:
                if p.poll() is not None and p.stdout:
                    pytest.fail(f"un runtime e' terminato (codice {p.returncode}):\n{p.stdout.read().decode(errors='replace')}")
            assert time.monotonic() < deadline, f"macchine collegate: {listed}"
            await asyncio.sleep(0.1)

    async def run_goal(self, text: str, timeout: float = 60) -> dict[str, Any]:  # noqa: ASYNC109
        goal_id = (await self.http.post("/api/goals", data={"text": text})).json()["goal_id"]
        deadline = time.monotonic() + timeout
        while (goal := (await self.http.get(f"/api/goals/{goal_id}")).json())["status"] not in ("completed", "failed"):
            assert time.monotonic() < deadline, goal
            await asyncio.sleep(0.1)
        return goal


@pytest.fixture
async def root(tmp_path: Path) -> AsyncIterator[Path]:
    yield tmp_path


async def test_remote_machine_connects_and_agent_works_on_both(root: Path) -> None:
    model = ScriptedModel([
        call("machines_list", {}),
        call("fs_write", {"path": "qui.txt", "content": "server", "machine": "server"}),
        call("fs_write", {"path": "la.txt", "content": "remota", "machine": "officina"}),
        call("env_info", {"machine": "officina"}),
        say("fatto su due macchine"),
    ])
    async with LiveServer(root, model) as srv:
        token = await srv.token()
        srv.start_runtime("officina", token)
        listed = await srv.wait_machines({"server", "officina"})
        assert listed["default"] == "server"
        assert {m["name"]: m["kind"] for m in listed["machines"]} == {"server": "locale", "officina": "remota"}

        goal = await srv.run_goal("Scrivi un file su ciascuna macchina")
        assert goal["status"] == "completed", goal

        done = [e["data"] for e in goal["events"] if e["type"] == "bridge.tool.completed"]
        assert all(not d["is_error"] for d in done), done
        machines = {m["name"] for m in done[0]["result"]["machines"]}
        assert machines == {"server", "officina"}
        assert done[3]["result"]["hostname"] == socket.gethostname()

    assert (root / "server-ws" / "qui.txt").read_text() == "server"
    assert (root / "officina-ws" / "la.txt").read_text() == "remota"
    assert not (root / "server-ws" / "la.txt").exists()


async def test_tools_carry_the_machine_argument(root: Path) -> None:
    async with LiveServer(root, ScriptedModel([])) as srv:
        srv.start_runtime("officina", await srv.token())
        await srv.wait_machines({"server", "officina"})
    # dopo l'uscita il server ha chiuso i collegamenti; il controllo degli schemi e' in-process:
    from bridge_server.tools import MachineToolHost, McpToolHost

    host = MachineToolHost(default="a")
    local = McpToolHost(local_runtime(root / "a-ws", root / "a-data"))
    host.add("a", local)
    try:
        tools = {t["function"]["name"]: t["function"] for t in await host.list_tools()}
    finally:
        await local.close()
    assert "machines_list" in tools
    assert tools["fs_transfer"]["parameters"]["properties"]["destination_machine"]["enum"] == ["a"]
    assert tools["exec_run"]["parameters"]["properties"]["machine"]["enum"] == ["a"]
    assert "exec_run" in tools and "machine" not in tools["exec_run"]["parameters"].get("required", [])


async def test_wrong_token_is_refused_and_runtime_stops(root: Path) -> None:
    async with LiveServer(root, ScriptedModel([])) as srv:
        await srv.token()
        proc = srv.start_runtime("intrusa", "bft_sbagliato")
        out, _ = await asyncio.to_thread(proc.communicate, timeout=60)
        assert proc.returncode == 2, out.decode(errors="replace")
        assert "rifiutato" in out.decode(errors="replace")
        listed = (await srv.http.get("/api/machines")).json()
        assert [m["name"] for m in listed["machines"]] == ["server"]


async def test_machine_reconnects_after_drop_and_revoked_token_disconnects(root: Path) -> None:
    async with LiveServer(root, ScriptedModel([]), local=False) as srv:
        r = await srv.http.post("/api/machines/tokens", json={"label": "officina"})
        token, token_id = r.json()["token"], r.json()["id"]
        first = srv.start_runtime("officina", token)
        await srv.wait_machines({"officina"})

        # la macchina cade: sparisce dall'elenco; un nuovo processo con lo stesso nome si ricollega
        first.kill()
        first.wait(10)
        srv.runtimes.remove(first)
        await srv.wait_machines(set())
        srv.start_runtime("officina", token)
        listed = await srv.wait_machines({"officina"})
        assert listed["default"] == "officina"  # senza runtime locale la prima macchina remota e' quella di default

        evs = (await srv.http.get("/api/events")).json()
        kinds = [e["type"] for e in evs if e["type"].startswith("bridge.machine.")]
        assert kinds == ["bridge.machine.connected", "bridge.machine.disconnected", "bridge.machine.connected"]

        # revocare il token chiude il collegamento e il runtime smette di riprovare
        proc = srv.runtimes.pop()
        assert (await srv.http.delete(f"/api/machines/tokens/{token_id}")).json() == {"ok": True}
        await srv.wait_machines(set())
        await asyncio.to_thread(proc.wait, 60)
        assert proc.returncode == 2


async def test_action_repository_is_shared_between_machines(root: Path) -> None:
    import yaml
    from conftest import EXAMPLE_ACTION

    manifest = yaml.safe_load((EXAMPLE_ACTION / "action.yaml").read_text(encoding="utf-8"))
    files = {p.name: p.read_text(encoding="utf-8") for p in EXAMPLE_ACTION.iterdir() if p.suffix == ".py"}
    (root / "officina-ws").mkdir(parents=True)
    (root / "officina-ws" / "note.txt").write_text("rosso verde verde\n", encoding="utf-8")
    model = ScriptedModel([
        call("action_create", {"manifest": manifest, "files": files, "machine": "officina"}),  # 'machine' ignorato: il repository e' uno
        call("action_test", {"id": "text_word_count", "version": "1.0.0", "machine": "officina"}),
        call("action_register", {"id": "text_word_count", "version": "1.0.0"}),
        call("text_word_count", {"path": "note.txt", "top": 1, "machine": "officina"}),
        say("contate sull'officina"),
    ])
    async with LiveServer(root, model) as srv:
        srv.start_runtime("officina", await srv.token())
        await srv.wait_machines({"server", "officina"})
        goal = await srv.run_goal("Crea, verifica sull'officina, registra e usa un'azione")
        done = [e["data"] for e in goal["events"] if e["type"] == "bridge.tool.completed"]
        assert all(not d["is_error"] for d in done), done
        assert done[1]["result"]["passed"] is True
        assert done[3]["tool"] == "text_word_count"
        assert done[3]["result"]["result"]["most_common"] == [{"word": "verde", "count": 2}]

        # il repository (sul server) ha la verifica fatta sull'officina ed e' l'unico posto dove l'azione e' nata
        action = (await srv.http.get("/api/actions/text_word_count")).json()
        assert action["status"] == "registered"
        assert [v["passed"] for v in action["verifications"]] == [True]

    assert (root / "server-data" / "actions" / "actions" / "text_word_count" / "1.0.0" / "main.py").is_file()
    assert (root / "officina-data" / "actions" / "actions" / "text_word_count" / "1.0.0" / "main.py").is_file()


async def test_files_and_folders_travel_between_machines(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from bridge_server import tools

    monkeypatch.setattr(tools, "TRANSFER_CHUNK", 64 * 1024)  # piu' pezzi per file anche in un test veloce
    render = os.urandom(300_000)
    scene = root / "officina-ws" / "scena"
    (scene / "dettagli").mkdir(parents=True)
    (scene / "render.png").write_bytes(render)
    (scene / "dettagli" / "note.txt").write_bytes(b"luce calda\n")
    (scene / "vuoto.txt").write_bytes(b"")
    (root / "server-ws").mkdir(parents=True)
    (root / "server-ws" / "brief.txt").write_text("rendi la scena\n", encoding="utf-8")

    model = ScriptedModel([
        call("fs_transfer", {"source_path": "brief.txt", "destination_machine": "officina", "destination_path": "in/brief.txt"}),
        call("fs_transfer", {"source_machine": "officina", "source_path": "scena", "destination_path": "risultati/scena"}),
        call("fs_transfer", {"source_machine": "officina", "source_path": "scena", "destination_path": "risultati/scena"}),
        call("fs_transfer", {"source_machine": "officina", "source_path": "scena", "destination_path": "risultati/scena", "overwrite": True}),
        call("fs_transfer", {"source_machine": "officina", "source_path": "non-esiste.txt", "destination_path": "x.txt"}),
        say("risultati riportati sul server"),
    ])
    async with LiveServer(root, model) as srv:
        srv.start_runtime("officina", await srv.token())
        await srv.wait_machines({"server", "officina"})
        goal = await srv.run_goal("Porta il brief all'officina e riporta la scena")
        done = [e["data"] for e in goal["events"] if e["type"] == "bridge.tool.completed"]
        assert [d["is_error"] for d in done] == [False, False, True, False, True], done
        assert done[0]["result"]["destination_machine"] == "officina"
        assert done[1]["result"]["file_count"] == 3
        assert done[1]["result"]["bytes"] == len(render) + len("luce calda\n")
        assert "esiste" in str(done[2]["result"])  # senza overwrite non sostituisce
        assert done[3]["result"]["file_count"] == 3

    assert (root / "officina-ws" / "in" / "brief.txt").read_text(encoding="utf-8") == "rendi la scena\n"
    copy = root / "server-ws" / "risultati" / "scena"
    assert (copy / "render.png").read_bytes() == render
    assert (copy / "dettagli" / "note.txt").read_text(encoding="utf-8") == "luce calda\n"
    assert (copy / "vuoto.txt").read_bytes() == b""
    assert not list(copy.rglob("*.bridge-part"))
    assert not (root / "server-ws" / "x.txt").exists()
