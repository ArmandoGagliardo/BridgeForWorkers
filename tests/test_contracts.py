from __future__ import annotations

import copy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from bridge_contracts import (
    EVENT_TYPES,
    ContractViolation,
    load_action_manifest,
    load_schema,
    load_tool_catalog,
    make_event,
    validate_action_manifest,
    validate_event,
    validate_tool_catalog,
)
from jsonschema import Draft202012Validator

from conftest import EXAMPLE_ACTION


@pytest.mark.parametrize("name", ["action.schema", "event.schema", "tool-catalog.schema"])
def test_schemas_are_valid_json_schema(name: str) -> None:
    Draft202012Validator.check_schema(load_schema(name))


# --------------------------------------------------------------------------- azioni


@pytest.fixture
def manifest() -> dict:
    return yaml.safe_load((EXAMPLE_ACTION / "action.yaml").read_text(encoding="utf-8"))


def test_example_action_is_valid() -> None:
    m = load_action_manifest(EXAMPLE_ACTION)
    assert m["id"] == "text_word_count"


def test_example_action_verification_command_passes(tmp_path: Path) -> None:
    work = tmp_path / "action"
    shutil.copytree(EXAMPLE_ACTION, work)
    m = load_action_manifest(work)
    cmd = m["verification"]["command"].split()
    assert cmd[0] == "python"
    result = subprocess.run([sys.executable, *cmd[1:]], cwd=work, capture_output=True, text=True,
                            timeout=m["verification"]["timeout_seconds"])
    assert result.returncode == 0, result.stdout + result.stderr


def _errors(m: dict, action_dir: Path | None = None) -> list[str]:
    return [str(e) for e in validate_action_manifest(m, action_dir)]


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda m: m.update(id="image.convert"), "id"),
        (lambda m: m.update(version="1.0"), "version"),
        (lambda m: m.update(entrypoint="../escape.py:run"), "entrypoint"),
        (lambda m: m.update(entrypoint="C:/tools/x.py"), "entrypoint"),
        (lambda m: m.update(entrypoint="main.js"), "entrypoint"),
        (lambda m: m.update(entrypoint="main.py:not-valid"), "entrypoint"),
        (lambda m: m.update(kind="banana"), "kind"),
        (lambda m: m["parameters"].update(type="string"), "parameters"),
        (lambda m: m["parameters"].update(properties={"x": {"type": 12}}), "parameters"),
        (lambda m: m["dependencies"].update(python=["not a requirement!!"]), "dependencies.python[0]"),
        (lambda m: m["dependencies"].update(actions=[{"id": "text_word_count", "version": ">=1"}]), "se stessa"),
        (lambda m: m["dependencies"].update(actions=[{"id": "other_action", "version": "about 2"}]), "dependencies.actions[0].version"),
        (lambda m: m["compatibility"].update(os=[]), "compatibility.os"),
        (lambda m: m["provenance"].update(created_at="2026-12-01T10:00:00"), "provenance.created_at"),
        (lambda m: m["examples"][0]["parameters"].update(top=1000), "examples[0].parameters"),
        (lambda m: m.update(unexpected=True), "unexpected"),
        (lambda m: m.pop("verification"), "verification"),
    ],
)
def test_invalid_manifests_are_rejected(manifest: dict, mutate, fragment: str) -> None:
    m = copy.deepcopy(manifest)
    mutate(m)
    errors = _errors(m)
    assert errors, "il manifest doveva essere rifiutato"
    assert any(fragment in e for e in errors), errors


def test_missing_entrypoint_file_is_rejected(tmp_path: Path, manifest: dict) -> None:
    (tmp_path / "action.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    with pytest.raises(ContractViolation, match="main.py"):
        load_action_manifest(tmp_path)


# --------------------------------------------------------------------------- eventi

SAMPLE_DATA = {
    "bridge.goal.created": {"goal_id": "g1", "text": "Converti le PNG in WebP"},
    "bridge.directive.added": {"goal_id": "g1", "text": "Usa qualita' 90"},
    "bridge.goal.status": {"goal_id": "g1", "status": "completed", "summary": "Convertite 12 immagini"},
    "bridge.agent.message": {"agent_id": "a1", "role": "assistant", "content": "Inizio", "model": "openai/x"},
    "bridge.tool.called": {"call_id": "c1", "tool": "env_info", "arguments": {}},
    "bridge.tool.completed": {"call_id": "c1", "tool": "env_info", "is_error": False, "result": {"os": "windows"}},
    "bridge.exec.output": {"exec_id": "e1", "stream": "stdout", "chunk": "ok\n"},
    "bridge.exec.finished": {"exec_id": "e1", "reason": "exited", "exit_code": 0},
    "bridge.action.created": {"action_id": "text_word_count", "version": "1.0.0"},
    "bridge.action.verified": {"action_id": "text_word_count", "version": "1.0.0", "passed": True, "machine_id": "m1"},
    "bridge.action.registered": {"action_id": "text_word_count", "version": "1.0.0"},
    "bridge.stop.requested": {"scope": "goal", "target_id": "g1"},
    "bridge.machine.connected": {"name": "workstation-render", "os": "windows", "hostname": "WS-01"},
    "bridge.machine.disconnected": {"name": "workstation-render"},
    "bridge.error": {"message": "boom"},
}


def test_every_event_type_has_sample() -> None:
    assert set(SAMPLE_DATA) == set(EVENT_TYPES)


@pytest.mark.parametrize("event_type", sorted(SAMPLE_DATA))
def test_make_event_produces_valid_cloudevent(event_type: str) -> None:
    event = make_event(event_type, SAMPLE_DATA[event_type], source="bridge://server", subject="g1")
    assert event["specversion"] == "1.0"
    assert validate_event(event) == []


@pytest.mark.parametrize(
    ("event_type", "data"),
    [
        ("bridge.tool.called", {"call_id": "c1", "tool": "env_info"}),
        ("bridge.exec.finished", {"exec_id": "e1", "reason": "crashed"}),
        ("bridge.goal.created", {"goal_id": "g1"}),
        ("bridge.error", {"message": "x", "extra": 1}),
    ],
)
def test_make_event_rejects_bad_data(event_type: str, data: dict) -> None:
    with pytest.raises(ContractViolation):
        make_event(event_type, data, source="bridge://server")


def test_unknown_event_type_rejected() -> None:
    with pytest.raises(ContractViolation):
        make_event("bridge.something.else", {}, source="bridge://server")


def test_event_time_must_have_timezone() -> None:
    event = make_event("bridge.error", {"message": "x"}, source="bridge://server")
    event["time"] = "2026-12-01T10:00:00"
    assert validate_event(event)


# --------------------------------------------------------------------------- catalogo


def test_tool_catalog_is_valid() -> None:
    catalog = load_tool_catalog()
    assert validate_tool_catalog(catalog) == []
    names = [t["name"] for t in catalog["tools"]]
    assert "env_info" in names
    assert all("." not in n for n in names)


def test_tool_catalog_rejects_duplicates() -> None:
    catalog = copy.deepcopy(load_tool_catalog())
    catalog["tools"].append(copy.deepcopy(catalog["tools"][0]))
    assert any("duplicato" in str(e) for e in validate_tool_catalog(catalog))
