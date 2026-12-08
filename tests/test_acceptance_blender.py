"""Test di accettazione della Fase 2 con un modello reale: lavoro su un'altra macchina con un software vero.

Due runtime collegati a un Bridge Server reale: ``server`` (senza Blender) e ``render`` (con Blender nel
PATH del solo processo runtime, come su una workstation dedicata). All'agente si chiede un'immagine fatta
con Blender, riportata sul server. Nessuna integrazione Blender esiste nel Bridge: l'agente deve trovare
la macchina giusta, costruire l'azione, verificarla dove gira Blender, registrarla, usarla e riportare il file.

Gira solo con un modello configurato (come test_acceptance.py) e con Blender disponibile:
``BRIDGE_BLENDER_DIR`` = cartella che contiene l'eseguibile ``blender`` (in CI lo scarica il workflow).
"""

from __future__ import annotations

import os
import shutil
import struct
from pathlib import Path

import pytest
from test_acceptance import MODEL, gateway
from test_remote import LiveServer

BLENDER_DIR = os.environ.get("BRIDGE_BLENDER_DIR")

pytestmark = [
    pytest.mark.e2e_model,
    pytest.mark.skipif(MODEL is None, reason="nessun modello configurato: imposta OPENAI_API_KEY o BRIDGE_E2E_MODEL"),
    pytest.mark.skipif(not BLENDER_DIR or not shutil.which("blender", path=BLENDER_DIR),
                       reason="Blender non disponibile: imposta BRIDGE_BLENDER_DIR"),
]


def png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "non e' un PNG"
    assert data[12:16] == b"IHDR"
    return struct.unpack(">II", data[16:24])


def transcript(goal: dict) -> str:
    lines = []
    for e in goal["events"]:
        d = e["data"]
        if e["type"] == "bridge.tool.called":
            lines.append(f"-> {d['tool']} {str(d.get('arguments'))[:300]}")
        elif e["type"] == "bridge.tool.completed":
            lines.append(f"<- {'ERR ' if d.get('is_error') else ''}{str(d.get('result'))[:1200]}")
        elif e["type"] == "bridge.agent.message" and d.get("content"):
            lines.append(f"## {d['content'][:500]}")
    return "\n".join(lines)


async def test_agent_renders_with_blender_on_another_machine_and_brings_the_image_back(tmp_path: Path) -> None:
    env = dict(os.environ, PATH=BLENDER_DIR + os.pathsep + os.environ.get("PATH", ""))
    async with LiveServer(tmp_path, gateway(), model_name=MODEL, max_steps=60) as srv:
        srv.start_runtime("render", await srv.token(), env=env)
        await srv.wait_machines({"server", "render"})
        goal = await srv.run_goal(
            "Mi serve un'immagine PNG di 320x240 pixel con un cubo rosso su sfondo chiaro, fatta con Blender. "
            "Blender e' installato su una delle macchine collegate: trovala. Costruisci per il rendering un'azione "
            "riutilizzabile che riceva colore e dimensioni, verificala sulla macchina dove gira Blender e registrala. "
            "Poi usala per produrre l'immagine e copiala sulla macchina 'server' in risultati/cubo.png.",
            timeout=1500,
        )
        log = transcript(goal)
        assert goal["status"] == "completed", log

        image = tmp_path / "server-ws" / "risultati" / "cubo.png"
        assert image.is_file(), "immagine non riportata sul server\n" + log
        assert png_size(image.read_bytes()) == (320, 240), log

        calls = [e["data"] for e in goal["events"] if e["type"] == "bridge.tool.called"]
        ids = {c["arguments"]["id"] for c in calls if c["tool"] == "action_register"}
        details = [(await srv.http.get(f"/api/actions/{i}")).json() for i in sorted(ids)]
        registered = [d for d in details if d.get("status") == "registered"]
        assert registered, "nessuna azione registrata\n" + log
        assert any(v["passed"] for d in registered for v in d["verifications"]), log

        names = {d["id"] for d in registered}
        used = [c for c in calls if c["tool"] in names or (c["tool"] == "action_run" and c["arguments"].get("id") in names)]
        assert any(c["arguments"].get("machine") == "render" for c in used), "azione non eseguita sulla macchina render\n" + log
        assert any(c["tool"] == "fs_transfer" for c in calls), log
