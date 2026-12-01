"""Primitive su file, cartelle e processi.

I percorsi relativi si risolvono rispetto alla cartella di lavoro del runtime;
quelli assoluti valgono come sono. I limiti sono quelli dell'utente con cui gira
il runtime: nessun filtro aggiuntivo.
"""

from __future__ import annotations

import base64
import codecs
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psutil

from .execution import kill_tree


def resolve(path: str, root: Path) -> Path:
    p = Path(path).expanduser()
    return p if p.is_absolute() else root / p


def fs_read(args: dict[str, Any], root: Path) -> dict[str, Any]:
    path = resolve(args["path"], root)
    encoding = args.get("encoding", "text")
    offset = args.get("offset", 0)
    limit = args.get("limit", 1_048_576)
    size = path.stat().st_size
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read(limit)
    if encoding == "base64":
        content, used = base64.b64encode(data).decode("ascii"), len(data)
    else:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        try:
            content = decoder.decode(data, final=offset + len(data) >= size)
        except UnicodeDecodeError as e:
            raise ValueError(f"il file non e' testo UTF-8 (byte {offset + e.start}); rileggilo con encoding=base64") from None
        used = len(data) - len(decoder.getstate()[0])
    return {
        "path": str(path),
        "encoding": encoding,
        "content": content,
        "size_bytes": size,
        "offset": offset,
        "bytes_read": used,
        "eof": offset + used >= size,
    }


def fs_write(args: dict[str, Any], root: Path) -> dict[str, Any]:
    path = resolve(args["path"], root)
    data = base64.b64decode(args["content"], validate=True) if args.get("encoding") == "base64" else args["content"].encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab" if args.get("append") else "wb") as f:
        f.write(data)
    return {"path": str(path), "bytes_written": len(data), "size_bytes": path.stat().st_size}


def _entry(p: Path) -> dict[str, Any]:
    try:
        st = p.stat()
        kind = "dir" if p.is_dir() else "file" if p.is_file() else "other"
        return {
            "path": str(p),
            "type": kind,
            "size_bytes": st.st_size if kind == "file" else None,
            "modified": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
    except OSError:
        return {"path": str(p), "type": "other", "size_bytes": None, "modified": None}


def fs_list(args: dict[str, Any], root: Path) -> dict[str, Any]:
    path = resolve(args["path"], root)
    if not path.is_dir():
        raise NotADirectoryError(f"non e' una cartella: {path}")
    pattern = args.get("pattern", "*")
    limit = args.get("max_entries", 1000)
    it = path.rglob(pattern) if args.get("recursive") else path.glob(pattern)
    entries, truncated = [], False
    for p in it:
        if len(entries) >= limit:
            truncated = True
            break
        entries.append(_entry(p))
    entries.sort(key=lambda e: e["path"])
    return {"path": str(path), "entries": entries, "truncated": truncated}


def fs_move(args: dict[str, Any], root: Path) -> dict[str, Any]:
    src = resolve(args["source"], root)
    dst = resolve(args["destination"], root)
    if not src.exists():
        raise FileNotFoundError(f"sorgente inesistente: {src}")
    if dst.exists():
        if not args.get("overwrite"):
            raise FileExistsError(f"la destinazione esiste: {dst} (usa overwrite=true)")
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return {"source": str(src), "destination": str(dst)}


def fs_delete(args: dict[str, Any], root: Path) -> dict[str, Any]:
    path = resolve(args["path"], root)
    if path.is_dir() and not path.is_symlink():
        if not args.get("recursive"):
            raise IsADirectoryError(f"e' una cartella: {path} (usa recursive=true)")
        shutil.rmtree(path)
    else:
        path.unlink()
    return {"path": str(path), "deleted": True}


def proc_list(args: dict[str, Any]) -> dict[str, Any]:
    needle = (args.get("name_contains") or "").lower()
    limit = args.get("max_entries", 500)
    out, truncated = [], False
    for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info", "username"]):
        info = p.info
        name = info.get("name") or ""
        if needle and needle not in name.lower():
            continue
        if len(out) >= limit:
            truncated = True
            break
        mem = info.get("memory_info")
        out.append({
            "pid": info["pid"],
            "name": name,
            "cmdline": " ".join(info.get("cmdline") or []),
            "memory_rss_bytes": mem.rss if mem else None,
            "username": info.get("username"),
        })
    return {"processes": out, "truncated": truncated}


def proc_kill(args: dict[str, Any]) -> dict[str, Any]:
    pid = args["pid"]
    if pid == os.getpid():
        raise PermissionError("il runtime non termina se stesso: usa exec_stop o ferma il servizio")
    if not psutil.pid_exists(pid):
        raise ProcessLookupError(f"nessun processo con pid {pid}")
    if args.get("tree", True):
        killed = kill_tree(pid)
    else:
        p = psutil.Process(pid)
        p.terminate()
        try:
            p.wait(timeout=3)
        except psutil.TimeoutExpired:
            p.kill()
        killed = [pid]
    return {"killed": killed}
