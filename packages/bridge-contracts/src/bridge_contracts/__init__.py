"""Contratti condivisi del Bridge.

Le fonti di verita' sono i file JSON in ``schemas/``: sono indipendenti dal
linguaggio, cosi' un agente puo' produrre azioni o eventi validi in qualsiasi
linguaggio. Questo modulo li carica e aggiunge i controlli che JSON Schema da
solo non sa esprimere.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet

__all__ = [
    "ContractError",
    "ContractViolation",
    "EVENT_TYPES",
    "MANIFEST_FILENAME",
    "load_action_manifest",
    "load_schema",
    "load_tool_catalog",
    "make_event",
    "tools_up_to_phase",
    "validate_action_manifest",
    "validate_event",
    "validate_tool_catalog",
]

MANIFEST_FILENAME = "action.yaml"


@dataclass(frozen=True, slots=True)
class ContractError:
    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.path or '<root>'}: {self.message}"


class ContractViolation(ValueError):
    def __init__(self, what: str, errors: list[ContractError]):
        self.errors = errors
        lines = "\n".join(f"  - {e}" for e in errors)
        super().__init__(f"{what} non rispetta il contratto:\n{lines}")


@cache
def load_schema(name: str) -> dict[str, Any]:
    """Carica uno schema da ``schemas/<name>.json`` (es. 'action.schema')."""
    text = resources.files(__package__).joinpath("schemas", f"{name}.json").read_text("utf-8")
    schema = json.loads(text)
    return schema


@cache
def _validator(name: str) -> Draft202012Validator:
    schema = load_schema(name)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _schema_errors(name: str, instance: Any) -> list[ContractError]:
    errors = sorted(_validator(name).iter_errors(instance), key=lambda e: list(e.absolute_path))
    return [ContractError(_path(e.absolute_path), e.message) for e in errors]


def _path(parts: Any) -> str:
    out = ""
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else str(p))
    return out


def _is_rfc3339(value: str) -> bool:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})", value):
        return False
    try:
        datetime.fromisoformat(value.replace("z", "Z").replace("t", "T"))
    except ValueError:
        return False
    return True


def _json_schema_errors(path: str, schema: Any) -> list[ContractError]:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        return [ContractError(path, f"non e' un JSON Schema valido: {e.message}")]
    return []


# --------------------------------------------------------------------------- azioni


def validate_action_manifest(manifest: Any, action_dir: Path | None = None) -> list[ContractError]:
    """Restituisce gli errori del manifest; lista vuota se e' valido.

    Con ``action_dir`` controlla anche che l'entrypoint esista dentro la cartella.
    """
    errors = _schema_errors("action.schema", manifest)
    if errors:
        return errors

    m: dict[str, Any] = manifest
    errors += _json_schema_errors("parameters", m["parameters"])
    errors += _json_schema_errors("outputs", m["outputs"])

    if not _is_rfc3339(m["provenance"]["created_at"]):
        errors.append(ContractError("provenance.created_at", "deve essere una data-ora RFC 3339 con fuso orario"))

    entry_file = m["entrypoint"]
    if m["kind"] == "python":
        entry_file, _, func = m["entrypoint"].partition(":")
        if not entry_file.endswith(".py"):
            errors.append(ContractError("entrypoint", "per kind=python deve essere 'file.py' o 'file.py:funzione'"))
        if func and not func.isidentifier():
            errors.append(ContractError("entrypoint", f"'{func}' non e' un nome di funzione Python valido"))

    deps = m["dependencies"]
    for i, req in enumerate(deps.get("python", [])):
        try:
            Requirement(req)
        except InvalidRequirement as e:
            errors.append(ContractError(f"dependencies.python[{i}]", f"requisito PEP 508 non valido: {e}"))
    for i, dep in enumerate(deps.get("actions", [])):
        if dep["id"] == m["id"]:
            errors.append(ContractError(f"dependencies.actions[{i}].id", "un'azione non puo' dipendere da se stessa"))
        try:
            SpecifierSet(dep["version"])
        except InvalidSpecifier:
            errors.append(ContractError(f"dependencies.actions[{i}].version", f"vincolo di versione non valido: {dep['version']!r}"))

    if not errors:
        params = Draft202012Validator(m["parameters"])
        for i, example in enumerate(m.get("examples", [])):
            for e in params.iter_errors(example["parameters"]):
                errors.append(ContractError(f"examples[{i}].parameters{('.' + _path(e.absolute_path)) if e.absolute_path else ''}", e.message))

    if action_dir is not None:
        root = action_dir.resolve()
        target = (root / entry_file).resolve()
        if not target.is_relative_to(root):
            errors.append(ContractError("entrypoint", "punta fuori dalla cartella dell'azione"))
        elif not target.is_file():
            errors.append(ContractError("entrypoint", f"il file '{entry_file}' non esiste nella cartella dell'azione"))

    return errors


def load_action_manifest(action_dir: str | Path) -> dict[str, Any]:
    """Legge e valida ``action.yaml`` da una cartella; solleva ContractViolation se non valido."""
    action_dir = Path(action_dir)
    path = action_dir / MANIFEST_FILENAME
    with path.open("r", encoding="utf-8") as f:
        manifest = yaml.safe_load(f)
    errors = validate_action_manifest(manifest, action_dir)
    if errors:
        raise ContractViolation(str(path), errors)
    return manifest


# --------------------------------------------------------------------------- eventi

EVENT_TYPES: tuple[str, ...] = tuple(load_schema("event.schema")["$defs"]["eventType"]["enum"])


def validate_event(event: Any) -> list[ContractError]:
    errors = _schema_errors("event.schema", event)
    if not errors and not _is_rfc3339(event["time"]):
        errors.append(ContractError("time", "deve essere una data-ora RFC 3339 con fuso orario"))
    return errors


def make_event(type: str, data: dict[str, Any], *, source: str, subject: str | None = None) -> dict[str, Any]:
    """Crea un evento CloudEvents 1.0 valido; solleva ContractViolation se 'data' non rispetta il tipo."""
    event: dict[str, Any] = {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": source,
        "type": type,
        "time": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "datacontenttype": "application/json",
        "data": data,
    }
    if subject is not None:
        event["subject"] = subject
    errors = validate_event(event)
    if errors:
        raise ContractViolation(f"evento {type}", errors)
    return event


# --------------------------------------------------------------------------- catalogo strumenti


def validate_tool_catalog(catalog: Any) -> list[ContractError]:
    errors = _schema_errors("tool-catalog.schema", catalog)
    if errors:
        return errors
    seen: set[str] = set()
    for i, tool in enumerate(catalog["tools"]):
        if tool["name"] in seen:
            errors.append(ContractError(f"tools[{i}].name", f"nome duplicato: {tool['name']}"))
        seen.add(tool["name"])
        errors += _json_schema_errors(f"tools[{i}].input_schema", tool["input_schema"])
        if "output_schema" in tool:
            errors += _json_schema_errors(f"tools[{i}].output_schema", tool["output_schema"])
    return errors


@cache
def load_tool_catalog() -> dict[str, Any]:
    catalog = load_schema("runtime-tools")
    errors = validate_tool_catalog(catalog)
    if errors:
        raise ContractViolation("runtime-tools.json", errors)
    return catalog


CONTRACT_MARKER = "x-bridge-contract"


def _expand_contracts(node: Any) -> Any:
    """Sostituisce ``{"x-bridge-contract": "<schema>"}`` con lo schema del contratto, cosi' il modello vede
    il contratto completo (es. il manifest di action_create) nei parametri dello strumento."""
    if isinstance(node, dict):
        if CONTRACT_MARKER in node:
            schema = load_schema(node[CONTRACT_MARKER])
            defs = schema.get("$defs", {})
            body = {k: v for k, v in schema.items() if k not in ("$schema", "$id", "$defs")}
            return _expand_contracts(_inline_refs(body, defs))
        return {k: _expand_contracts(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_expand_contracts(v) for v in node]
    return node


def _inline_refs(node: Any, defs: dict[str, Any]) -> Any:
    """Risolve i ``$ref`` locali (#/$defs/...), che fuori dallo schema originale non sarebbero piu' validi."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            rest = {k: v for k, v in node.items() if k != "$ref"}
            return _inline_refs({**defs[ref.removeprefix("#/$defs/")], **rest}, defs)
        return {k: _inline_refs(v, defs) for k, v in node.items()}
    if isinstance(node, list):
        return [_inline_refs(v, defs) for v in node]
    return node


def tools_up_to_phase(phase: int) -> dict[str, dict[str, Any]]:
    """Strumenti del catalogo disponibili fino alla fase indicata, per nome, con i contratti espansi."""
    return {t["name"]: _expand_contracts(t) for t in load_tool_catalog()["tools"] if t["phase"] <= phase}
