"""Knowledge e Memory Service ed Event Log.

Un solo file SQLite (``bridge.db``) contiene:
- ``events``: log append-only di eventi CloudEvents validati, fonte di verita' per
  interfaccia e ripresa delle attivita';
- ``notes``: memoria persistente scritta dagli agenti, cercabile per parole
  (FTS5) e, se c'e' un embedder, per significato.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bridge_contracts import ContractViolation, make_event, validate_event

__all__ = ["Embedder", "EventLog", "MemoryStore", "memory_tools"]

Embedder = Callable[[list[str]], list[list[float]]]
_RRF_K = 60

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL,
    source TEXT NOT NULL,
    subject TEXT,
    time TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_by_subject ON events (subject, seq);
CREATE INDEX IF NOT EXISTS events_by_type ON events (type, seq);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id TEXT,
    content TEXT NOT NULL,
    tags TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(content, tags, tokenize = 'unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS note_embeddings (
    note_id INTEGER NOT NULL,
    model TEXT NOT NULL,
    vector TEXT NOT NULL,
    PRIMARY KEY (note_id, model)
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class _Db:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()


# --------------------------------------------------------------------------- event log


class EventLog:
    def __init__(self, path: Path):
        self._db = _Db(path)
        self._appended = threading.Condition()

    def append(self, event: dict[str, Any]) -> int:
        """Aggiunge un evento validato; un id gia' presente non viene duplicato. Restituisce il seq."""
        errors = validate_event(event)
        if errors:
            raise ContractViolation(f"evento {event.get('type')}", errors)
        with self._db.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO events (id, type, source, subject, time, data) VALUES (?, ?, ?, ?, ?, ?)",
                (event["id"], event["type"], event["source"], event.get("subject"), event["time"], json.dumps(event["data"], ensure_ascii=False)),
            )
            seq = db.execute("SELECT seq FROM events WHERE id = ?", (event["id"],)).fetchone()["seq"]
        with self._appended:
            self._appended.notify_all()
        return seq

    def emit(self, type_: str, data: dict[str, Any], *, source: str, subject: str | None = None) -> dict[str, Any]:
        event = make_event(type_, data, source=source, subject=subject)
        event["seq"] = self.append(event)
        return event

    def read(
        self,
        after_seq: int = 0,
        *,
        subject: str | None = None,
        types: list[str] | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE seq > ?"
        params: list[Any] = [after_seq]
        if subject is not None:
            sql += " AND subject = ?"
            params.append(subject)
        if types:
            sql += f" AND type IN ({','.join('?' * len(types))})"
            params += types
        sql += " ORDER BY seq LIMIT ?"
        params.append(limit)
        with self._db.connect() as db:
            rows = db.execute(sql, params).fetchall()
        out = []
        for r in rows:
            event = {
                "specversion": "1.0", "id": r["id"], "source": r["source"], "type": r["type"], "time": r["time"],
                "datacontenttype": "application/json", "data": json.loads(r["data"]), "seq": r["seq"],
            }
            if r["subject"] is not None:
                event["subject"] = r["subject"]
            out.append(event)
        return out

    def last_seq(self) -> int:
        with self._db.connect() as db:
            row = db.execute("SELECT MAX(seq) AS s FROM events").fetchone()
        return row["s"] or 0

    def wait(self, after_seq: int, timeout: float) -> bool:
        """Blocca finche' esiste un evento con seq > after_seq o scade il timeout (solo nello stesso processo)."""
        with self._appended:
            return self._appended.wait_for(lambda: self.last_seq() > after_seq, timeout=timeout)


# --------------------------------------------------------------------------- memoria


def _fts_query(query: str) -> str | None:
    tokens = re.findall(r"\w+", query.lower())
    return " OR ".join(f'"{t}"' for t in tokens) if tokens else None


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class MemoryStore:
    def __init__(self, path: Path, embedder: Embedder | None = None, embedding_model: str | None = None):
        self._db = _Db(path)
        self.embedder = embedder
        self.embedding_model = embedding_model or ("custom" if embedder else None)

    def write(self, content: str, goal_id: str | None = None, tags: list[str] | None = None) -> dict[str, Any]:
        tags = sorted(set(tags or []))
        created = _now()
        with self._db.connect() as db:
            cur = db.execute(
                "INSERT INTO notes (goal_id, content, tags, created_at) VALUES (?, ?, ?, ?)",
                (goal_id, content, json.dumps(tags, ensure_ascii=False), created),
            )
            note_id = cur.lastrowid
            db.execute("INSERT INTO notes_fts (rowid, content, tags) VALUES (?, ?, ?)", (note_id, content, " ".join(tags)))
        warning = None
        if self.embedder is not None:
            try:
                [vector] = self.embedder([content])
                with self._db.connect() as db:
                    db.execute("INSERT OR REPLACE INTO note_embeddings (note_id, model, vector) VALUES (?, ?, ?)",
                               (note_id, self.embedding_model, json.dumps(vector)))
            except Exception as e:  # la ricerca testuale resta disponibile
                warning = f"embedding non calcolato: {type(e).__name__}: {e}"
        out: dict[str, Any] = {"id": note_id, "created_at": created}
        if warning:
            out["warning"] = warning
        return out

    def search(self, query: str, goal_id: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        """Note piu' pertinenti. Con goal_id: le note di quell'obiettivo e quelle globali."""
        scope = "(goal_id = ? OR goal_id IS NULL)" if goal_id is not None else "1 = 1"
        scope_params: list[Any] = [goal_id] if goal_id is not None else []
        rankings: list[list[int]] = []
        with self._db.connect() as db:
            fts = _fts_query(query)
            if fts:
                rows = db.execute(
                    f"SELECT notes.id FROM notes_fts JOIN notes ON notes.id = notes_fts.rowid "
                    f"WHERE notes_fts MATCH ? AND {scope} ORDER BY bm25(notes_fts) LIMIT 200",
                    [fts, *scope_params],
                ).fetchall()
                rankings.append([r["id"] for r in rows])
            vectors = []
            if self.embedder is not None:
                vectors = db.execute(
                    f"SELECT e.note_id, e.vector FROM note_embeddings e JOIN notes ON notes.id = e.note_id WHERE e.model = ? AND {scope}",
                    [self.embedding_model, *scope_params],
                ).fetchall()
        if vectors:
            [qv] = self.embedder([query])  # type: ignore[misc]
            scored = sorted(((v["note_id"], _cosine(qv, json.loads(v["vector"]))) for v in vectors), key=lambda s: s[1], reverse=True)
            rankings.append([note_id for note_id, _ in scored[:200]])

        fused: dict[int, float] = {}
        for ranking in rankings:
            for rank, note_id in enumerate(ranking):
                fused[note_id] = fused.get(note_id, 0.0) + 1.0 / (_RRF_K + rank + 1)
        top = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        if not top:
            return []
        with self._db.connect() as db:
            rows = {r["id"]: r for r in db.execute(
                f"SELECT * FROM notes WHERE id IN ({','.join('?' * len(top))})", [i for i, _ in top]
            ).fetchall()}
        return [
            {
                "id": note_id,
                "content": rows[note_id]["content"],
                "goal_id": rows[note_id]["goal_id"],
                "tags": json.loads(rows[note_id]["tags"]),
                "created_at": rows[note_id]["created_at"],
                "score": round(score, 6),
            }
            for note_id, score in top
        ]


def memory_tools(memory: MemoryStore) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
    return {
        "memory_write": lambda a: memory.write(a["content"], a.get("goal_id"), a.get("tags")),
        "memory_search": lambda a: {"results": memory.search(a["query"], a.get("goal_id"), a.get("limit", 10))},
    }
