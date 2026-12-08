"""Abbinamento delle macchine remote: token generati dal server, salvati solo come hash."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: Nomi validi per una macchina: diventano valori dell'argomento 'machine' degli strumenti.
MACHINE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Pairing:
    """Token di abbinamento in ``<data>/pairing.json``. Un token vale per tutte le macchine che lo usano
    finche' non viene revocato; il server ne conserva solo l'hash."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        return json.loads(self.path.read_text(encoding="utf-8")).get("tokens", [])

    def _save(self, tokens: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"tokens": tokens}, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def create(self, label: str = "") -> dict[str, Any]:
        token = "bft_" + secrets.token_urlsafe(32)
        entry = {"id": secrets.token_hex(6), "label": label, "sha256": _hash(token),
                 "created_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")}
        with self._lock:
            tokens = self._load()
            tokens.append(entry)
            self._save(tokens)
        return {"id": entry["id"], "label": label, "token": token, "created_at": entry["created_at"]}

    def match(self, token: str | None) -> str | None:
        """Id del token se e' valido, altrimenti None."""
        if not token:
            return None
        digest = _hash(token)
        return next((t["id"] for t in self._load() if hmac.compare_digest(digest, t["sha256"])), None)

    def list(self) -> list[dict[str, Any]]:
        return [{k: t[k] for k in ("id", "label", "created_at")} for t in self._load()]

    def revoke(self, token_id: str) -> bool:
        with self._lock:
            tokens = self._load()
            kept = [t for t in tokens if t["id"] != token_id]
            self._save(kept)
        return len(kept) != len(tokens)
