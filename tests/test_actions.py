"""Ciclo di vita delle azioni attraverso il runtime MCP: ambienti uv reali, esecuzioni reali."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

import pytest
import yaml
from bridge_actions import ActionStore
from bridge_runtime.execution import ExecRegistry
from bridge_runtime.server import build_server, runtime_tools
from mcp import Client

from conftest import EXAMPLE_ACTION


@pytest.fixture
def server(tmp_path: Path):
    return build_server(runtime_tools(tmp_path / "ws", tmp_path / "data", ExecRegistry()))


async def call(client: Client, name: str, args: dict) -> dict:
    result = await client.call_tool(name, args)
    assert not result.is_error, result.content[0].text
    return result.structured_content


async def call_error(client: Client, name: str, args: dict) -> str:
    result = await client.call_tool(name, args)
    assert result.is_error, result.structured_content
    return result.content[0].text


def example() -> tuple[dict, dict[str, str]]:
    manifest = yaml.safe_load((EXAMPLE_ACTION / "action.yaml").read_text(encoding="utf-8"))
    files = {p.name: p.read_text(encoding="utf-8") for p in EXAMPLE_ACTION.iterdir() if p.suffix == ".py"}
    return manifest, files


def manifest_for(action_id: str, description: str, **overrides: Any) -> dict:
    m = {
        "schema_version": 1,
        "id": action_id,
        "version": "1.0.0",
        "description": description,
        "kind": "python",
        "entrypoint": "main.py:run",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": True},
        "outputs": {"type": "object"},
        "dependencies": {"python": [], "system": [], "actions": []},
        "compatibility": {"os": ["windows", "linux", "macos"]},
        "verification": {"command": "python test_main.py", "timeout_seconds": 120},
        "provenance": {"created_by": "test", "created_at": "2026-12-01T10:00:00Z", "parent_version": None},
    }
    m.update(overrides)
    return m


async def test_full_lifecycle_create_test_register_search_run(server, tmp_path: Path) -> None:
    manifest, files = example()
    sample = tmp_path / "testo.txt"
    sample.write_text("uno due due tre tre tre\n", encoding="utf-8")
    async with Client(server) as client:
        created = await call(client, "action_create", {"manifest": manifest, "files": files})
        assert created["status"] == "draft" and created["warnings"] == []

        assert (await call(client, "action_search", {"query": "contare parole file"}))["results"] == []
        drafts = (await call(client, "action_search", {"query": "contare parole file", "include_drafts": True}))["results"]
        assert drafts[0]["id"] == "text_word_count" and drafts[0]["status"] == "draft"

        assert "verifiche superate" in await call_error(client, "action_register", {"id": "text_word_count", "version": "1.0.0"})
        assert "versioni registrate" in await call_error(client, "action_run", {"id": "text_word_count", "parameters": {"path": str(sample)}})

        tested = await call(client, "action_test", {"id": "text_word_count", "version": "1.0.0"})
        assert tested["passed"] is True, tested["output"]
        await call(client, "action_register", {"id": "text_word_count", "version": "1.0.0"})

        found = (await call(client, "action_search", {"query": "parole"}))["results"]
        assert [r["id"] for r in found] == ["text_word_count"]
        assert found[0]["verified_on"] and found[0]["status"] == "registered"

        ran = await call(client, "action_run", {"id": "text_word_count", "parameters": {"path": str(sample), "top": 1}})
        assert ran["version"] == "1.0.0"
        assert ran["result"]["words"] == 6
        assert ran["result"]["most_common"] == [{"word": "tre", "count": 3}]

        # i percorsi relativi nei parametri valgono rispetto al workspace, come per gli altri strumenti
        (tmp_path / "ws" / "note").mkdir(parents=True, exist_ok=True)
        (tmp_path / "ws" / "note" / "a.txt").write_text("alfa beta\n", encoding="utf-8")
        relative = await call(client, "action_run", {"id": "text_word_count", "parameters": {"path": "note/a.txt"}})
        assert relative["result"]["words"] == 2

        got = await call(client, "action_get", {"id": "text_word_count"})
        assert {f["path"] for f in got["files"]} == {"action.yaml", "main.py", "test_main.py"}
        assert got["verifications"][0]["passed"] is True

        assert "immutabile" in await call_error(client, "action_create", {"manifest": manifest, "files": files})


async def test_failing_verification_then_fixed_draft(server) -> None:
    m = manifest_for("sum_numbers", "Somma una lista di numeri e restituisce il totale.",
                     parameters={"type": "object", "required": ["values"], "properties": {"values": {"type": "array", "items": {"type": "number"}}}},
                     outputs={"type": "object", "required": ["total"], "properties": {"total": {"type": "number"}}})
    broken = {"main.py": "def run(values):\n    return {'total': sum(values) + 1}\n",
              "test_main.py": "from main import run\nassert run([1, 2])['total'] == 3, run([1, 2])\nprint('ok')\n"}
    async with Client(server) as client:
        await call(client, "action_create", {"manifest": m, "files": broken})
        failed = await call(client, "action_test", {"id": "sum_numbers", "version": "1.0.0"})
        assert failed["passed"] is False and "AssertionError" in failed["output"]
        assert "verifiche superate" in await call_error(client, "action_register", {"id": "sum_numbers", "version": "1.0.0"})

        fixed = dict(broken, **{"main.py": "def run(values):\n    return {'total': sum(values)}\n"})
        await call(client, "action_create", {"manifest": m, "files": fixed})
        assert (await call(client, "action_test", {"id": "sum_numbers", "version": "1.0.0"}))["passed"] is True
        await call(client, "action_register", {"id": "sum_numbers", "version": "1.0.0"})

        assert "values" in await call_error(client, "action_run", {"id": "sum_numbers", "parameters": {"values": "non una lista"}})
        assert (await call(client, "action_run", {"id": "sum_numbers", "parameters": {"values": [1.5, 2.5]}}))["result"] == {"total": 4.0}


async def test_output_outside_contract_is_rejected(server) -> None:
    m = manifest_for("bad_output", "Restituisce un risultato che viola il proprio contratto.",
                     outputs={"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}})
    files = {"main.py": "def run():\n    return {'n': 'dieci'}\n", "test_main.py": "print('ok')\n"}
    async with Client(server) as client:
        await call(client, "action_create", {"manifest": m, "files": files})
        assert "outputs" in await call_error(client, "action_run", {"id": "bad_output", "version": "1.0.0", "parameters": {}})


async def test_python_dependency_installed_in_isolated_env(server) -> None:
    m = manifest_for("toml_dump", "Serializza un dizionario in testo TOML usando tomli-w.",
                     dependencies={"python": ["tomli-w==1.2.0"], "system": [], "actions": []},
                     parameters={"type": "object", "required": ["data"], "properties": {"data": {"type": "object"}}},
                     outputs={"type": "object", "required": ["toml"], "properties": {"toml": {"type": "string"}}})
    files = {"main.py": "import tomli_w\n\ndef run(data):\n    return {'toml': tomli_w.dumps(data)}\n",
             "test_main.py": "from main import run\nassert run({'a': 1})['toml'].strip() == 'a = 1'\nprint('ok')\n"}
    async with Client(server) as client:
        await call(client, "action_create", {"manifest": m, "files": files})
        tested = await call(client, "action_test", {"id": "toml_dump", "version": "1.0.0"})
        assert tested["passed"] is True, tested["output"]
        ran = await call(client, "action_run", {"id": "toml_dump", "version": "1.0.0", "parameters": {"data": {"nome": "bridge"}}})
        assert ran["result"]["toml"].strip() == 'nome = "bridge"'


async def test_script_entrypoint_uses_params_and_result_files(server) -> None:
    m = manifest_for("echo_upper", "Restituisce il testo ricevuto in maiuscolo, come script con file di parametri.",
                     entrypoint="script.py",
                     parameters={"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}},
                     outputs={"type": "object", "required": ["upper"], "properties": {"upper": {"type": "string"}}})
    script = (
        "import json, os\n"
        "p = json.load(open(os.environ['BRIDGE_PARAMS_FILE'], encoding='utf-8'))\n"
        "json.dump({'upper': p['text'].upper()}, open(os.environ['BRIDGE_RESULT_FILE'], 'w', encoding='utf-8'))\n"
    )
    async with Client(server) as client:
        await call(client, "action_create", {"manifest": m, "files": {"script.py": script, "test_main.py": "print('ok')\n"}})
        ran = await call(client, "action_run", {"id": "echo_upper", "version": "1.0.0", "parameters": {"text": "perché"}})
        assert ran["result"] == {"upper": "PERCHÉ"}


async def test_composition_calls_registered_dependency(server) -> None:
    base = manifest_for("double_value", "Raddoppia un numero intero.",
                        parameters={"type": "object", "required": ["x"], "properties": {"x": {"type": "integer"}}},
                        outputs={"type": "object", "required": ["y"], "properties": {"y": {"type": "integer"}}})
    composite = manifest_for("quadruple_value", "Quadruplica un numero chiamando due volte l'azione double_value.",
                             dependencies={"python": [], "system": [], "actions": [{"id": "double_value", "version": ">=1,<2"}]},
                             parameters=base["parameters"], outputs=base["outputs"])
    caller = (
        "import json, os, subprocess\n\n"
        "def call(action_id, params):\n"
        "    out = subprocess.run([os.environ['BRIDGE_PYTHON'], '-m', 'bridge_actions', '--store', os.environ['BRIDGE_ACTIONS_STORE'],\n"
        "                          'run', action_id, '--params', json.dumps(params)], capture_output=True, text=True, check=True)\n"
        "    return json.loads(out.stdout)\n\n"
        "def run(x):\n"
        "    return {'y': call('double_value', {'x': call('double_value', {'x': x})['y']})['y']}\n"
    )
    async with Client(server) as client:
        created = await call(client, "action_create", {"manifest": composite, "files": {"main.py": caller, "test_main.py": "print('ok')\n"}})
        assert any("double_value" in w for w in created["warnings"])
        assert "double_value" in await call_error(client, "action_run", {"id": "quadruple_value", "version": "1.0.0", "parameters": {"x": 3}})

        await call(client, "action_create", {"manifest": base, "files": {"main.py": "def run(x):\n    return {'y': 2 * x}\n", "test_main.py": "print('ok')\n"}})
        assert (await call(client, "action_test", {"id": "double_value", "version": "1.0.0"}))["passed"]
        await call(client, "action_register", {"id": "double_value", "version": "1.0.0"})

        ran = await call(client, "action_run", {"id": "quadruple_value", "version": "1.0.0", "parameters": {"x": 3}})
        assert ran["result"] == {"y": 12}


async def test_missing_system_program_fails_verification(server) -> None:
    m = manifest_for("needs_missing_tool", "Richiede un programma che non esiste su nessuna macchina.",
                     dependencies={"python": [], "system": ["programma-inesistente-bridge"], "actions": []})
    async with Client(server) as client:
        created = await call(client, "action_create", {"manifest": m, "files": {"main.py": "def run():\n    return {}\n", "test_main.py": "print('ok')\n"}})
        assert any("programma-inesistente-bridge" in w for w in created["warnings"])
        tested = await call(client, "action_test", {"id": "needs_missing_tool", "version": "1.0.0"})
        assert tested["passed"] is False and "programma-inesistente-bridge" in tested["output"]


async def test_exec_stop_all_stops_running_action(server) -> None:
    m = manifest_for("sleep_long", "Attende a lungo, per provare lo stop.")
    async with Client(server) as client:
        await call(client, "action_create", {"manifest": m, "files": {"main.py": "import time\n\ndef run():\n    time.sleep(120)\n    return {}\n", "test_main.py": "print('ok')\n"}})
        await call(client, "action_test", {"id": "sleep_long", "version": "1.0.0"})  # prepara l'ambiente
        task = asyncio.create_task(client.call_tool("action_run", {"id": "sleep_long", "version": "1.0.0", "parameters": {}}))
        for _ in range(100):
            if (await call(client, "exec_stop", {"all": True}))["stopped"]:
                break
            await asyncio.sleep(0.1)
        result = await asyncio.wait_for(task, timeout=30)
    assert result.is_error and "stopped" in result.content[0].text


async def test_invalid_files_rejected(server) -> None:
    manifest, files = example()
    async with Client(server) as client:
        assert "percorso" in await call_error(client, "action_create", {"manifest": manifest, "files": {**files, "../fuori.py": "x"}})
        assert "action.yaml" in await call_error(client, "action_create", {"manifest": manifest, "files": {**files, "action.yaml": "x"}})
        assert "main.py" in await call_error(client, "action_create", {"manifest": manifest, "files": {"test_main.py": files["test_main.py"]}})
        bad = copy.deepcopy(manifest)
        bad["id"] = "Has.Dots"
        assert "id" in await call_error(client, "action_create", {"manifest": bad, "files": files})


def test_search_ranks_relevant_action_first(tmp_path: Path) -> None:
    store = ActionStore(tmp_path)
    for action_id, desc in [
        ("image_resize", "Ridimensiona immagini PNG e JPG mantenendo le proporzioni."),
        ("pdf_merge", "Unisce piu' file PDF in un unico documento."),
        ("csv_to_excel", "Converte un file CSV in un foglio Excel xlsx."),
    ]:
        store.put_draft(manifest_for(action_id, desc), {"main.py": "def run():\n    return {}\n"})
    assert [r["id"] for r in store.search("unire documenti pdf", include_drafts=True)][0] == "pdf_merge"
    assert [r["id"] for r in store.search("convertire csv excel", include_drafts=True)][0] == "csv_to_excel"
    assert store.search("???", include_drafts=True) == []


def test_search_fuses_embeddings_when_available(tmp_path: Path) -> None:
    """L'embedder qui e' una funzione deterministica scritta per il test: verifica la fusione dei ranking,
    non la qualita' semantica (che dipende dal modello di embedding configurato)."""
    vocabulary = ["foto", "immagine", "documento"]

    def embed(texts: list[str]) -> list[list[float]]:
        return [[float(t.lower().count(w)) for w in vocabulary] for t in texts]

    store = ActionStore(tmp_path, embedder=embed, embedding_model="test-bow")
    store.put_draft(manifest_for("image_resize", "Ridimensiona una immagine."), {"main.py": "def run():\n    return {}\n"})
    store.index_embedding("image_resize", "1.0.0")
    store.put_draft(manifest_for("pdf_merge", "Unisce un documento."), {"main.py": "def run():\n    return {}\n"})
    store.index_embedding("pdf_merge", "1.0.0")
    results = store.search("immagine", include_drafts=True)
    assert results[0]["id"] == "image_resize"
