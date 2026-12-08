"""Action Repository: versioni delle azioni su disco, indice SQLite e ricerca.

Layout di ``root``:
    actions/<id>/<version>/      file dell'azione, con action.yaml
    envs/<id>/<version>/         ambiente Python isolato (creato da envs.py)
    index.db                     versioni, verifiche, indice di ricerca, embedding

Le versioni registrate sono immutabili: una modifica richiede una nuova versione.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from bridge_contracts import MANIFEST_FILENAME, ContractError, ContractViolation, validate_action_manifest

Embedder = Callable[[list[str]], list[list[float]]]
"""Testi -> vettori. Facoltativo: senza, la ricerca e' solo testuale (FTS5)."""

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_INLINE_FILE_BYTES = 200_000
_RRF_K = 60

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS versions (
    id TEXT NOT NULL,
    version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'registered')),
    manifest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    registered_at TEXT,
    PRIMARY KEY (id, version)
);
CREATE TABLE IF NOT EXISTS verifications (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL,
    version TEXT NOT NULL,
    machine_id TEXT NOT NULL,
    os TEXT NOT NULL,
    passed INTEGER NOT NULL,
    exit_code INTEGER,
    output_excerpt TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS verifications_by_version ON verifications (id, version);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(
    id UNINDEXED, version UNINDEXED, body, tokenize = 'unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS embeddings (
    id TEXT NOT NULL,
    version TEXT NOT NULL,
    model TEXT NOT NULL,
    vector TEXT NOT NULL,
    PRIMARY KEY (id, version, model)
);
"""


class ActionError(Exception):
    """Errore che l'agente puo' correggere (versione inesistente, file non valido, ...)."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def semver_key(version: str) -> tuple:
    """Ordinamento SemVer 2.0.0: le pre-release vengono prima della release."""
    m = _SEMVER.match(version)
    if not m:
        raise ActionError(f"versione non SemVer: {version}")
    major, minor, patch, pre = m.groups()
    if pre is None:
        pre_key: tuple = (1,)
    else:
        parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split("."))
        pre_key = (0, parts)
    return (int(major), int(minor), int(patch), pre_key)


def search_text(manifest: dict[str, Any]) -> str:
    """Testo indicizzato: tutto cio' che un agente potrebbe cercare."""
    parts = [manifest["id"].replace("_", " "), manifest["description"], manifest.get("notes", ""), manifest["kind"]]
    for name, spec in manifest["parameters"].get("properties", {}).items():
        parts.append(name.replace("_", " "))
        if isinstance(spec, dict) and isinstance(spec.get("description"), str):
            parts.append(spec["description"])
    for name in manifest["outputs"].get("properties", {}):
        parts.append(name.replace("_", " "))
    for ex in manifest.get("examples", []):
        parts.append(ex.get("description", ""))
    parts += [a["name"] for a in manifest["compatibility"].get("requires_apps", [])]
    parts += manifest["dependencies"].get("system", [])
    parts += manifest["compatibility"]["os"]
    return "\n".join(p for p in parts if p)


def _fts_query(query: str) -> str | None:
    tokens = re.findall(r"\w+", query.lower())
    if not tokens:
        return None
    return " OR ".join(f'"{t}"' for t in tokens)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def check_relative_path(rel: str) -> PurePosixPath:
    p = PurePosixPath(rel.replace("\\", "/"))
    if not rel or p.is_absolute() or re.match(r"^[A-Za-z]:", rel) or ".." in p.parts or p.parts[0] in ("", "."):
        raise ActionError(f"percorso di file non valido: {rel!r} (serve un percorso relativo dentro l'azione)")
    return p


@dataclass(frozen=True)
class Verification:
    machine_id: str
    os: str
    passed: bool
    exit_code: int | None
    output_excerpt: str
    at: str


class ActionStore:
    def __init__(self, root: Path, embedder: Embedder | None = None, embedding_model: str | None = None):
        self.root = root
        self.embedder = embedder
        self.embedding_model = embedding_model or ("custom" if embedder else None)
        (root / "actions").mkdir(parents=True, exist_ok=True)
        (root / "envs").mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.root / "index.db", timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    # ------------------------------------------------------------------ percorsi

    def action_dir(self, action_id: str, version: str) -> Path:
        return self.root / "actions" / action_id / version

    def env_dir(self, action_id: str, version: str) -> Path:
        return self.root / "envs" / action_id / version

    # ------------------------------------------------------------------ lettura

    def status(self, action_id: str, version: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT status FROM versions WHERE id = ? AND version = ?", (action_id, version)).fetchone()
        return row["status"] if row else None

    def manifest(self, action_id: str, version: str) -> dict[str, Any]:
        with self._db() as db:
            row = db.execute("SELECT manifest FROM versions WHERE id = ? AND version = ?", (action_id, version)).fetchone()
        if row is None:
            raise ActionError(f"azione {action_id} {version} inesistente")
        return json.loads(row["manifest"])

    def versions(self, action_id: str) -> list[tuple[str, str]]:
        """(versione, stato), dalla piu' recente."""
        with self._db() as db:
            rows = db.execute("SELECT version, status FROM versions WHERE id = ?", (action_id,)).fetchall()
        return sorted(((r["version"], r["status"]) for r in rows), key=lambda v: semver_key(v[0]), reverse=True)

    def registered(self) -> list[dict[str, Any]]:
        """Ultima versione registrata di ogni azione, con il manifest, ordinate per id."""
        with self._db() as db:
            rows = db.execute("SELECT id, version, manifest FROM versions WHERE status = 'registered'").fetchall()
        latest: dict[str, Any] = {}
        for r in rows:
            if r["id"] not in latest or semver_key(r["version"]) > semver_key(latest[r["id"]]["version"]):
                latest[r["id"]] = {"id": r["id"], "version": r["version"], "manifest": json.loads(r["manifest"])}
        return [latest[k] for k in sorted(latest)]

    def latest_registered(self, action_id: str) -> str | None:
        return next((v for v, s in self.versions(action_id) if s == "registered"), None)

    def resolve(self, action_id: str, version: str | None) -> str:
        """Versione esplicita, oppure l'ultima registrata."""
        if version:
            if self.status(action_id, version) is None:
                raise ActionError(f"azione {action_id} {version} inesistente")
            return version
        latest = self.latest_registered(action_id)
        if latest is None:
            if self.versions(action_id):
                raise ActionError(f"{action_id} non ha versioni registrate: indica la versione della bozza")
            raise ActionError(f"azione {action_id} inesistente")
        return latest

    def verifications(self, action_id: str, version: str) -> list[Verification]:
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM verifications WHERE id = ? AND version = ? ORDER BY seq", (action_id, version)
            ).fetchall()
        return [Verification(r["machine_id"], r["os"], bool(r["passed"]), r["exit_code"], r["output_excerpt"], r["at"]) for r in rows]

    def files(self, action_id: str, version: str) -> list[dict[str, Any]]:
        root = self.action_dir(action_id, version)
        out = []
        for p in sorted(root.rglob("*")):
            if not p.is_file() or "__pycache__" in p.parts:
                continue
            rel = p.relative_to(root).as_posix()
            size = p.stat().st_size
            entry: dict[str, Any] = {"path": rel, "size_bytes": size, "content": None}
            if size <= MAX_INLINE_FILE_BYTES:
                try:
                    entry["content"] = p.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    pass
            out.append(entry)
        return out

    # ------------------------------------------------------------------ scrittura

    def put_draft(self, manifest: dict[str, Any], files: dict[str, str]) -> Path:
        """Scrive (o sostituisce) una bozza. Rifiuta di toccare una versione registrata."""
        errors = validate_action_manifest(manifest)
        if errors:
            raise ContractViolation("manifest", errors)
        action_id, version = manifest["id"], manifest["version"]
        if self.status(action_id, version) == "registered":
            raise ActionError(f"{action_id} {version} e' registrata e immutabile: crea una nuova versione")

        staging = Path(tempfile.mkdtemp(prefix=f".{action_id}-", dir=self.root / "actions"))
        try:
            for rel, content in files.items():
                p = check_relative_path(rel)
                if p.as_posix() == MANIFEST_FILENAME:
                    raise ActionError("action.yaml viene scritto dal manifest: non passarlo tra i file")
                data = content.encode("utf-8")
                if len(data) > MAX_FILE_BYTES:
                    raise ActionError(f"{rel}: oltre {MAX_FILE_BYTES} byte")
                target = staging / p
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            (staging / MANIFEST_FILENAME).write_text(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True), encoding="utf-8")
            errors = validate_action_manifest(manifest, staging)
            if errors:
                raise ContractViolation("azione", errors)
            final = self.action_dir(action_id, version)
            if final.exists():
                shutil.rmtree(final)
            final.parent.mkdir(parents=True, exist_ok=True)
            staging.rename(final)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

        with self._db() as db:
            db.execute(
                "INSERT INTO versions (id, version, status, manifest, created_at) VALUES (?, ?, 'draft', ?, ?) "
                "ON CONFLICT (id, version) DO UPDATE SET manifest = excluded.manifest, created_at = excluded.created_at",
                (action_id, version, json.dumps(manifest, ensure_ascii=False), now()),
            )
            db.execute("DELETE FROM verifications WHERE id = ? AND version = ?", (action_id, version))
            db.execute("DELETE FROM search WHERE id = ? AND version = ?", (action_id, version))
            db.execute("INSERT INTO search (id, version, body) VALUES (?, ?, ?)", (action_id, version, search_text(manifest)))
            db.execute("DELETE FROM embeddings WHERE id = ? AND version = ?", (action_id, version))
        return self.action_dir(action_id, version)

    def index_embedding(self, action_id: str, version: str) -> None:
        if self.embedder is None:
            return
        [vector] = self.embedder([search_text(self.manifest(action_id, version))])
        with self._db() as db:
            db.execute(
                "INSERT OR REPLACE INTO embeddings (id, version, model, vector) VALUES (?, ?, ?, ?)",
                (action_id, version, self.embedding_model, json.dumps(vector)),
            )

    def record_verification(self, action_id: str, version: str, v: Verification) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO verifications (id, version, machine_id, os, passed, exit_code, output_excerpt, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (action_id, version, v.machine_id, v.os, int(v.passed), v.exit_code, v.output_excerpt, v.at),
            )

    def mark_registered(self, action_id: str, version: str, *, require_verification: bool = True) -> None:
        """``require_verification=False`` solo per le copie installate dal repository condiviso, dove la verifica c'e' gia'."""
        if require_verification and not any(v.passed for v in self.verifications(action_id, version)):
            raise ActionError(f"{action_id} {version} non ha verifiche superate: esegui action_test prima di registrarla")
        with self._db() as db:
            db.execute(
                "UPDATE versions SET status = 'registered', registered_at = ? WHERE id = ? AND version = ?",
                (now(), action_id, version),
            )

    # ------------------------------------------------------------------ ricerca

    def search(self, query: str, limit: int = 10, include_drafts: bool = False) -> list[dict[str, Any]]:
        """Ricerca ibrida: FTS5 (bm25) e, se c'e' un embedder, similarita' coseno; fusione per rank reciproco.

        Un risultato per azione: l'ultima versione registrata (o l'ultima in assoluto con include_drafts).
        """
        allowed = ("draft", "registered") if include_drafts else ("registered",)
        with self._db() as db:
            rows = db.execute(
                f"SELECT id, version, status, manifest FROM versions WHERE status IN ({','.join('?' * len(allowed))})", allowed
            ).fetchall()
            candidates = {(r["id"], r["version"]): r for r in rows}
            rankings: list[list[tuple[str, str]]] = []
            fts = _fts_query(query)
            if fts:
                hits = db.execute(
                    "SELECT id, version FROM search WHERE search MATCH ? ORDER BY bm25(search)", (fts,)
                ).fetchall()
                rankings.append([(h["id"], h["version"]) for h in hits if (h["id"], h["version"]) in candidates])
            if self.embedder is not None:
                vectors = db.execute("SELECT id, version, vector FROM embeddings WHERE model = ?", (self.embedding_model,)).fetchall()
        if self.embedder is not None and vectors:
            [qv] = self.embedder([query])
            scored = [((v["id"], v["version"]), _cosine(qv, json.loads(v["vector"]))) for v in vectors if (v["id"], v["version"]) in candidates]
            rankings.append([k for k, _ in sorted(scored, key=lambda s: s[1], reverse=True)])

        fused: dict[tuple[str, str], float] = {}
        for ranking in rankings:
            for rank, key in enumerate(ranking):
                fused[key] = fused.get(key, 0.0) + 1.0 / (_RRF_K + rank + 1)

        best: dict[str, tuple[float, str]] = {}
        for (action_id, version), score in fused.items():
            current = best.get(action_id)
            newest = self._preferred_version(action_id, include_drafts)
            if version != newest:
                continue
            if current is None or score > current[0]:
                best[action_id] = (score, version)

        results = []
        for action_id, (score, version) in sorted(best.items(), key=lambda kv: kv[1][0], reverse=True)[:limit]:
            row = candidates[(action_id, version)]
            m = json.loads(row["manifest"])
            verified = sorted({v.os for v in self.verifications(action_id, version) if v.passed})
            results.append({
                "id": action_id,
                "version": version,
                "status": row["status"],
                "description": m["description"],
                "kind": m["kind"],
                "parameters": m["parameters"],
                "compatibility": m["compatibility"],
                "verified_on": verified,
                "score": round(score, 6),
            })
        return results

    def _preferred_version(self, action_id: str, include_drafts: bool) -> str | None:
        for version, status in self.versions(action_id):
            if include_drafts or status == "registered":
                return version
        return None


def contract_errors_text(errors: list[ContractError]) -> str:
    return "\n".join(f"- {e}" for e in errors)
