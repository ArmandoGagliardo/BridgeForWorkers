from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
import yaml
from bridge_contracts import ContractViolation, make_event
from bridge_memory import EventLog, MemoryStore
from bridge_runtime.execution import ExecRegistry
from bridge_runtime.server import build_server, runtime_tools
from mcp import Client

from conftest import EXAMPLE_ACTION


# --------------------------------------------------------------------------- event log


def test_event_log_appends_reads_and_survives_reopen(tmp_path: Path) -> None:
    db = tmp_path / "bridge.db"
    log = EventLog(db)
    e1 = log.emit("bridge.goal.created", {"goal_id": "g1", "text": "Prova"}, source="bridge://server", subject="g1")
    log.emit("bridge.goal.created", {"goal_id": "g2", "text": "Altro"}, source="bridge://server", subject="g2")
    e3 = log.emit("bridge.directive.added", {"goal_id": "g1", "text": "Piu' veloce"}, source="bridge://server", subject="g1")
    assert e1["seq"] < e3["seq"]

    reopened = EventLog(db)
    g1 = reopened.read(subject="g1")
    assert [e["type"] for e in g1] == ["bridge.goal.created", "bridge.directive.added"]
    assert g1[1]["data"] == {"goal_id": "g1", "text": "Piu' veloce"}
    assert [e["seq"] for e in reopened.read(after_seq=e1["seq"])] == [e1["seq"] + 1, e3["seq"]]
    assert [e["data"]["goal_id"] for e in reopened.read(types=["bridge.goal.created"])] == ["g1", "g2"]
    assert reopened.last_seq() == e3["seq"]


def test_event_log_is_idempotent_and_validates(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "bridge.db")
    event = make_event("bridge.error", {"message": "x"}, source="bridge://server")
    assert log.append(event) == log.append(event)
    assert len(log.read()) == 1
    bad = dict(event, id="altro", data={"message": ""})
    with pytest.raises(ContractViolation):
        log.append(bad)


def test_event_log_wait_wakes_on_append(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "bridge.db")
    assert log.wait(0, timeout=0.2) is False
    threading.Timer(0.2, lambda: log.emit("bridge.error", {"message": "x"}, source="t")).start()
    started = time.monotonic()
    assert log.wait(0, timeout=5) is True
    assert time.monotonic() - started < 4


# --------------------------------------------------------------------------- memoria


def test_memory_write_and_search_with_goal_scope(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "bridge.db")
    mem.write("Blender 4.2 si avvia in background con: blender -b --python script.py", tags=["blender", "cli"])
    mem.write("Il cliente vuole le immagini WebP con qualita' 85", goal_id="g1")
    mem.write("Il cliente vuole i PDF in A4", goal_id="g2")

    hits = mem.search("come avviare blender da riga di comando")
    assert hits and "blender -b" in hits[0]["content"]
    assert hits[0]["tags"] == ["blender", "cli"]

    g1 = mem.search("cliente qualita immagini", goal_id="g1")
    assert [h["goal_id"] for h in g1] == ["g1"]
    assert all(h["goal_id"] in ("g1", None) for h in mem.search("cliente blender", goal_id="g1"))
    assert mem.search("!!!") == []


def test_memory_persists_and_uses_embeddings_when_available(tmp_path: Path) -> None:
    """Embedder deterministico scritto per il test: verifica che i vettori siano salvati e usati nel ranking."""
    vocab = ["render", "pdf"]
    calls: list[list[str]] = []

    def embed(texts: list[str]) -> list[list[float]]:
        calls.append(texts)
        return [[float(t.lower().count(w)) for w in vocab] for t in texts]

    db = tmp_path / "bridge.db"
    MemoryStore(db, embedder=embed, embedding_model="test-bow").write("Il render finale va in D:/out")
    mem = MemoryStore(db, embedder=embed, embedding_model="test-bow")
    assert mem.search("render")[0]["content"] == "Il render finale va in D:/out"
    assert len(calls) == 2


def test_memory_embedding_failure_keeps_text_search(tmp_path: Path) -> None:
    def broken(texts: list[str]) -> list[list[float]]:
        raise ConnectionError("modello di embedding non raggiungibile")

    mem = MemoryStore(tmp_path / "bridge.db", embedder=broken)
    out = mem.write("nota importante sul deploy")
    assert "non raggiungibile" in out["warning"]
    mem.embedder = None
    assert mem.search("deploy")[0]["id"] == out["id"]


# --------------------------------------------------------------------------- via runtime


async def test_memory_tools_and_action_events_through_runtime(tmp_path: Path) -> None:
    data = tmp_path / "data"
    server = build_server(runtime_tools(tmp_path / "ws", data, ExecRegistry()))
    manifest = yaml.safe_load((EXAMPLE_ACTION / "action.yaml").read_text(encoding="utf-8"))
    files = {p.name: p.read_text(encoding="utf-8") for p in EXAMPLE_ACTION.iterdir() if p.suffix == ".py"}
    async with Client(server) as client:
        w = await client.call_tool("memory_write", {"content": "Le foto originali sono in E:/archivio", "goal_id": "g1", "tags": ["percorsi"]})
        assert not w.is_error, w.content[0].text
        s = await client.call_tool("memory_search", {"query": "dove sono le foto", "goal_id": "g1"})
        assert s.structured_content["results"][0]["id"] == w.structured_content["id"]

        await client.call_tool("action_create", {"manifest": manifest, "files": files})
        await client.call_tool("action_test", {"id": "text_word_count", "version": "1.0.0"})
        await client.call_tool("action_register", {"id": "text_word_count", "version": "1.0.0"})

    types = [e["type"] for e in EventLog(data / "bridge.db").read()]
    assert types == ["bridge.action.created", "bridge.action.verified", "bridge.action.registered"]
