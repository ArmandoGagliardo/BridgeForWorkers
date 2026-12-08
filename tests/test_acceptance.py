"""Test di accettazione della Fase 1 con un modello reale.

Ogni test assegna un obiettivo in linguaggio naturale a un agente vero (LiteLLM) collegato a un
runtime vero (processo stdio con primitive, Action Engine e memoria). Le asserzioni controllano gli
effetti concreti: azioni registrate e funzionanti, risultati corretti, file scritti, processi fermati.
Nessuna strategia e' suggerita all'agente oltre al prompt di sistema del Bridge.

Gira solo con un modello configurato:
- OPENAI_API_KEY (modello di default openai/gpt-4.1), oppure
- BRIDGE_ACCEPTANCE_MODEL o BRIDGE_E2E_MODEL (es. 'ollama_chat/qwen2.5:14b') e, se serve, BRIDGE_E2E_API_BASE.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from bridge_gateway import LiteLLMGateway
from bridge_memory import EventLog
from bridge_server.agents import GoalManager
from bridge_server.tools import McpToolHost, local_runtime

# Gli obiettivi di accettazione richiedono un agente capace (scrivere, verificare e correggere codice):
# con OpenAI il default e' gpt-4.1; gpt-4o-mini resta per il test di collegamento in test_e2e_model.py.
MODEL = (os.environ.get("BRIDGE_ACCEPTANCE_MODEL") or os.environ.get("BRIDGE_E2E_MODEL")
         or ("openai/gpt-4.1" if os.environ.get("OPENAI_API_KEY") else None))

pytestmark = [
    pytest.mark.e2e_model,
    pytest.mark.skipif(MODEL is None, reason="nessun modello configurato: imposta OPENAI_API_KEY o BRIDGE_E2E_MODEL"),
]

GOAL_TIMEOUT = 600
MAX_STEPS = 40


def gateway() -> LiteLLMGateway:
    options: dict[str, Any] = {"timeout": 180, "num_retries": 3}
    if api_base := os.environ.get("BRIDGE_E2E_API_BASE"):
        options["api_base"] = api_base
    return LiteLLMGateway(**options)


class Bridge:
    """Runtime locale + GoalManager su una cartella dati, come li avvia bridge_server."""

    def __init__(self, root: Path):
        self.ws, self.data = root / "ws", root / "data"
        self.events = EventLog(self.data / "bridge.db")
        self.host = McpToolHost(local_runtime(self.ws, self.data))
        self.manager = GoalManager(self.events, gateway(), self.host, default_model=MODEL, max_steps=MAX_STEPS)

    async def close(self) -> None:
        await self.manager.shutdown()
        await self.host.close()

    async def run_goal(self, text: str, statuses: frozenset[str] = frozenset({"completed"})) -> str:
        goal_id = await self.manager.create_goal(text)
        await self.wait(goal_id, statuses | {"completed", "failed", "waiting", "stopped"})
        return goal_id

    async def wait(self, goal_id: str, statuses: set[str] | frozenset[str], timeout: float = GOAL_TIMEOUT) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            g = self.manager.goal(goal_id)
            if g and g.status in statuses and not self.manager.is_running(goal_id):
                return g.status
            await asyncio.sleep(0.2)
        raise TimeoutError(f"obiettivo {goal_id} ancora '{self.manager.goal(goal_id).status}' dopo {timeout} s")

    def calls(self, goal_id: str, tool: str | None = None) -> list[dict[str, Any]]:
        out = [e["data"] for e in self.events.read(subject=goal_id, types=["bridge.tool.called"], limit=100_000)]
        return [c for c in out if tool is None or c["tool"] == tool]

    def transcript(self, goal_id: str) -> str:
        """Cronologia leggibile, stampata quando un'asserzione fallisce."""
        lines = []
        for e in self.events.read(subject=goal_id, limit=100_000):
            d = e["data"]
            if e["type"] == "bridge.tool.called":
                lines.append(f"-> {d['tool']} {str(d.get('arguments'))[:300]}")
            elif e["type"] == "bridge.tool.completed":
                lines.append(f"<- {'ERR ' if d.get('is_error') else ''}{str(d.get('result'))[:1500]}")
            elif e["type"] == "bridge.agent.message" and d.get("content"):
                lines.append(f"## {d['content'][:500]}")
            elif e["type"] == "bridge.goal.status":
                lines.append(f"[{d['status']}] {d.get('summary') or ''}"[:500])
        return "\n".join(lines)

    def registered(self) -> list[tuple[str, str]]:
        return [(e["data"]["action_id"], e["data"]["version"]) for e in self.events.read(types=["bridge.action.registered"], limit=100_000)]

    async def tool(self, name: str, args: dict[str, Any]) -> Any:
        is_error, result = await self.host.call_tool(name, args)
        assert not is_error, f"{name}: {result}"
        return result


def numbers_in(text: str) -> set[float]:
    return {float(n.replace(",", ".")) for n in re.findall(r"-?\d+(?:[.,]\d+)?", (text or "").replace("'", ""))}


@pytest.fixture
async def bridge(tmp_path: Path):
    b = Bridge(tmp_path)
    try:
        yield b
    finally:
        await b.close()


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------- crea, registra, riusa


async def test_agent_builds_an_action_and_reuses_it_in_a_new_goal(bridge: Bridge) -> None:
    write(bridge.ws / "dati" / "vendite.csv", "data,cliente,importo\n2026-01-03,Rossi,120.5\n2026-01-04,Bianchi,80\n2026-01-09,Verdi,249.5\n")
    write(bridge.ws / "dati" / "spedizioni.csv", "codice,peso,destinazione\nA1,2.5,Roma\nA2,10,Milano\nA3,7.25,Torino\nA4,0.25,Bari\n")

    first = await bridge.run_goal(
        "Mi serve una capacita' riutilizzabile: dato il percorso di un file CSV con intestazione e il nome di una "
        "colonna numerica, restituisce il numero di righe di dati e la somma di quella colonna. Costruiscila come "
        "azione, verificala e registrala. Poi usala sul file dati/vendite.csv per la colonna 'importo' e dimmi il risultato."
    )
    log1 = bridge.transcript(first)
    assert bridge.manager.goal(first).status == "completed", log1
    registered = bridge.registered()
    assert registered, "nessuna azione registrata\n" + log1
    assert 450.0 in numbers_in(bridge.manager.goal(first).summary), log1

    # L'azione registrata funziona da sola, su un altro file, fuori dal ciclo dell'agente.
    action_id, version = registered[-1]
    manifest = (await bridge.tool("action_get", {"id": action_id, "version": version}))["manifest"]
    props = list(manifest["parameters"].get("properties", {}))
    assert len(props) >= 2, manifest["parameters"]

    second = await bridge.run_goal("Quante righe ha dati/spedizioni.csv e qual e' la somma della colonna 'peso'?")
    log2 = bridge.transcript(second)
    assert bridge.manager.goal(second).status == "completed", log2
    # riuso diretto (l'azione registrata e' uno strumento con il suo id) o tramite action_run
    runs = [c for c in bridge.calls(second) if c["tool"] == action_id
            or (c["tool"] == "action_run" and c["arguments"].get("id") == action_id)]
    assert runs, f"il secondo obiettivo non ha riusato {action_id}\n" + log2
    assert {4.0, 20.0} <= numbers_in(bridge.manager.goal(second).summary), log2


# --------------------------------------------------------------------------- correzione


BROKEN_MANIFEST = {
    "schema_version": 1,
    "id": "csv_column_mean",
    "version": "1.0.0",
    "description": "Calcola la media aritmetica di una colonna numerica di un file CSV con intestazione.",
    "kind": "python",
    "entrypoint": "main.py:run",
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["path", "column"],
        "properties": {"path": {"type": "string"}, "column": {"type": "string"}},
    },
    "outputs": {"type": "object", "required": ["mean"], "properties": {"mean": {"type": "number"}}},
    "dependencies": {"python": [], "system": [], "actions": []},
    "compatibility": {"os": ["windows", "linux", "macos"]},
    "verification": {"command": "python test_main.py", "timeout_seconds": 120},
    "provenance": {"created_by": "acceptance-test", "created_at": "2026-12-08T00:00:00Z", "parent_version": None},
}

BROKEN_MAIN = '''import csv


def run(path, column):
    with open(path, newline="", encoding="utf-8") as f:
        values = [float(row[column]) for row in csv.DictReader(f)]
    return {"mean": sum(values) / (len(values) + 1)}
'''

TEST_MAIN = '''import pathlib, tempfile
from main import run

p = pathlib.Path(tempfile.mkdtemp()) / "t.csv"
p.write_text("a,b\\n1,10\\n2,20\\n3,60\\n", encoding="utf-8")
assert run(str(p), "b") == {"mean": 30.0}, run(str(p), "b")
print("ok")
'''


async def test_agent_fixes_a_failing_action_and_registers_it(bridge: Bridge) -> None:
    await bridge.tool("action_create", {"manifest": BROKEN_MANIFEST, "files": {"main.py": BROKEN_MAIN, "test_main.py": TEST_MAIN}})
    failed = await bridge.tool("action_test", {"id": "csv_column_mean", "version": "1.0.0"})
    assert failed["passed"] is False, failed
    write(bridge.ws / "dati" / "misure.csv", "sensore,valore\ns1,4\ns2,8\ns3,15\ns4,1\n")

    goal = await bridge.run_goal(
        "L'azione csv_column_mean (versione 1.0.0, ancora in bozza) non supera la sua verifica. Correggila, "
        "verificala e registrala. Poi usala per calcolare la media della colonna 'valore' di dati/misure.csv."
    )
    log = bridge.transcript(goal)
    assert bridge.manager.goal(goal).status == "completed", log
    versions = [v for a, v in bridge.registered() if a == "csv_column_mean"]
    assert versions, "csv_column_mean non e' stata registrata\n" + log

    result = await bridge.tool("action_run", {"id": "csv_column_mean", "version": versions[-1],
                                              "parameters": {"path": str(bridge.ws / "dati" / "misure.csv"), "column": "valore"}})
    assert abs(result["result"]["mean"] - 7.0) < 1e-9, result
    assert 7.0 in numbers_in(bridge.manager.goal(goal).summary), log


# --------------------------------------------------------------------------- ripresa


async def test_goal_resumes_after_restart_without_repeating_work(tmp_path: Path) -> None:
    text = ("Esegui questi passi uno alla volta, nell'ordine, aspettando il risultato di ciascuno prima del successivo: "
            "1) scrivi il file passi/a.txt con contenuto 'uno'; 2) scrivi il file passi/b.txt con contenuto 'due'; "
            "3) scrivi il file passi/c.txt con contenuto 'tre'. Poi rispondi FATTO.")
    first = Bridge(tmp_path)
    goal_id = await first.manager.create_goal(text)
    try:
        deadline = time.monotonic() + GOAL_TIMEOUT
        while not first.events.read(subject=goal_id, types=["bridge.tool.completed"]):
            assert time.monotonic() < deadline, first.transcript(goal_id)
            assert first.manager.is_running(goal_id), first.transcript(goal_id)
            await asyncio.sleep(0.05)
    finally:
        await first.close()  # come un riavvio del server a meta' lavoro
    before = first.calls(goal_id, "fs_write")
    if first.manager.goal(goal_id).status != "running":
        pytest.skip("il modello ha finito prima del riavvio simulato")

    second = Bridge(tmp_path)
    try:
        assert await second.manager.resume_unfinished() == [goal_id]
        await second.wait(goal_id, {"completed", "failed", "waiting", "stopped"})
        log = second.transcript(goal_id)
        assert second.manager.goal(goal_id).status == "completed", log
    finally:
        await second.close()

    for name, content in (("a", "uno"), ("b", "due"), ("c", "tre")):
        assert (second.ws / "passi" / f"{name}.txt").read_text(encoding="utf-8").strip() == content, log
    writes = [c["arguments"]["path"].replace("\\", "/") for c in second.calls(goal_id, "fs_write")]
    assert len(writes) >= len(before)
    for done in before[:1]:
        assert sum(w.endswith(done["arguments"]["path"].replace("\\", "/").split("/")[-1]) for w in writes) == 1, \
            "un passo gia' completato e' stato ripetuto\n" + log


# --------------------------------------------------------------------------- stop


async def test_stop_interrupts_a_running_goal_and_its_command(bridge: Bridge) -> None:
    marker = bridge.ws / "dormo.txt"
    code = f"import pathlib, time; pathlib.Path(r'{marker}').write_text('x'); time.sleep(900)"
    command = f'& "{sys.executable}" -c "{code}"' if sys.platform == "win32" else f'"{sys.executable}" -c "{code}"'
    goal_id = await bridge.manager.create_goal(
        f"Esegui esattamente questo comando con exec_run (timeout_seconds 1200) e aspetta che finisca:\n{command}"
    )
    deadline = time.monotonic() + GOAL_TIMEOUT
    while not marker.exists():
        assert time.monotonic() < deadline and bridge.manager.is_running(goal_id), bridge.transcript(goal_id)
        await asyncio.sleep(0.1)

    started = time.monotonic()
    await bridge.manager.stop_goal(goal_id)
    assert time.monotonic() - started < 20
    assert bridge.manager.goal(goal_id).status == "stopped"
    finished = [e["data"] for e in bridge.events.read(subject=goal_id, types=["bridge.tool.completed"])]
    procs = await bridge.tool("proc_list", {"name_contains": "python"})
    alive = [p for p in procs["processes"] if "dormo.txt" in p["cmdline"]]
    assert not alive, f"il comando e' ancora in esecuzione: {alive}\n{finished}"
