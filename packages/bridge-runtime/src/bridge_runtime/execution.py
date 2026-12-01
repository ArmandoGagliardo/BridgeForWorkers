"""Esecuzione di comandi: exec_run ed exec_stop.

Ogni comando parte in un nuovo gruppo di processi; timeout e stop terminano
l'intero albero (figli e nipoti), non solo la shell.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

OUTPUT_LIMIT_CHARS = 100_000
"""Per stream. Oltre il limite si tengono inizio e fine e si taglia il centro."""

_KILL_GRACE_S = 3.0


def shell_argv(command: str, shell: str) -> list[str]:
    """Riga di comando per la shell richiesta; 'auto' = PowerShell su Windows, bash (o sh) altrove."""
    if shell == "auto":
        shell = "powershell" if sys.platform == "win32" else ("bash" if shutil.which("bash") else "sh")
    match shell:
        case "powershell":
            exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
            prefix = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $OutputEncoding=[System.Text.Encoding]::UTF8\n"
            # -Command restituisce solo 0 o 1: si riporta il codice reale dell'ultimo comando nativo, come fa bash
            suffix = "\n$__ok = $?; if ($__ok) { exit 0 } elseif ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 }"
            return [exe, "-NoProfile", "-NonInteractive", "-Command", prefix + command + suffix]
        case "cmd":
            return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", f"chcp 65001>nul & {command}"]
        case "bash" | "sh":
            exe = shutil.which(shell)
            if exe is None:
                raise FileNotFoundError(f"shell '{shell}' non trovata su questa macchina")
            return [exe, "-c", command]
    raise ValueError(f"shell sconosciuta: {shell}")


def truncate_middle(text: str, limit: int = OUTPUT_LIMIT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n... [{omitted} caratteri omessi] ...\n{text[-tail:]}", True


def kill_tree(pid: int) -> list[int]:
    """Termina un processo e tutti i suoi discendenti; restituisce i pid terminati."""
    try:
        root = psutil.Process(pid)
        procs = [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        # gia' terminato, anche per una chiamata concorrente (stop e timeout insieme)
        return []
    for p in procs:
        try:
            p.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(procs, timeout=_KILL_GRACE_S)
    for p in alive:
        try:
            p.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=_KILL_GRACE_S)
    return [p.pid for p in procs]


def _kill_command(proc: subprocess.Popen[bytes]) -> None:
    kill_tree(proc.pid)
    if sys.platform != "win32":
        # su POSIX il comando ha un suo gruppo di processi: prende anche i discendenti gia' staccati dal padre
        import signal

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


@dataclass
class _Running:
    proc: subprocess.Popen[bytes]
    stopped: threading.Event = field(default_factory=threading.Event)


class ExecRegistry:
    """Comandi in corso su questo runtime, per poterli fermare."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: dict[str, _Running] = {}

    def running_ids(self) -> list[str]:
        with self._lock:
            return list(self._running)

    def run(self, args: dict[str, Any], default_cwd: Path) -> dict[str, Any]:
        exec_id = args.get("exec_id") or uuid.uuid4().hex[:12]
        timeout = args.get("timeout_seconds", 300)
        cwd = Path(args["cwd"]).expanduser() if args.get("cwd") else default_cwd
        if not cwd.is_absolute():
            cwd = default_cwd / cwd
        env = dict(args["full_env"]) if "full_env" in args else {**os.environ, **args.get("env", {})}

        def finished(reason: str, code: int | None, out: str = "", err: str = "") -> dict[str, Any]:
            out, t1 = truncate_middle(out)
            err, t2 = truncate_middle(err)
            return {"exec_id": exec_id, "reason": reason, "exit_code": code, "stdout": out, "stderr": err, "truncated": t1 or t2}

        try:
            # "argv" e' solo per uso interno (azioni, verifiche): non e' nel contratto di exec_run
            argv = list(args["argv"]) if "argv" in args else shell_argv(args["command"], args.get("shell", "auto"))
            if not cwd.is_dir():
                raise FileNotFoundError(f"cartella di lavoro inesistente: {cwd}")
            popen_kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE if "stdin" in args else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **popen_kwargs,
            )
        except (OSError, ValueError) as e:
            return finished("failed_to_start", None, err=f"{type(e).__name__}: {e}")

        running = _Running(proc)
        with self._lock:
            self._running[exec_id] = running

        chunks: dict[str, list[bytes]] = {"stdout": [], "stderr": []}

        def pump(stream: Any, key: str) -> None:
            for block in iter(lambda: stream.read1(65536), b""):
                chunks[key].append(block)
            stream.close()

        readers = [
            threading.Thread(target=pump, args=(proc.stdout, "stdout"), daemon=True),
            threading.Thread(target=pump, args=(proc.stderr, "stderr"), daemon=True),
        ]
        for r in readers:
            r.start()
        if "stdin" in args and proc.stdin is not None:
            try:
                proc.stdin.write(args["stdin"].encode("utf-8"))
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        reason = "exited"
        deadline = time.monotonic() + timeout
        try:
            while proc.poll() is None:
                if running.stopped.is_set():
                    reason = "stopped"
                    _kill_command(proc)
                    break
                if time.monotonic() > deadline:
                    reason = "timeout"
                    _kill_command(proc)
                    break
                time.sleep(0.05)
            proc.wait()
            if running.stopped.is_set():
                # exec_stop puo' terminare il processo prima che questo ciclo veda il flag
                reason = "stopped"
            for r in readers:
                r.join(timeout=5)
        finally:
            with self._lock:
                self._running.pop(exec_id, None)

        decode = lambda key: b"".join(chunks[key]).decode("utf-8", errors="replace")  # noqa: E731
        return finished(reason, proc.returncode if reason == "exited" else None, decode("stdout"), decode("stderr"))

    def stop(self, exec_id: str) -> dict[str, Any]:
        with self._lock:
            running = self._running.get(exec_id)
        if running is None:
            return {"exec_id": exec_id, "stopped": False}
        running.stopped.set()
        _kill_command(running.proc)
        return {"exec_id": exec_id, "stopped": True}

    def stop_all(self) -> list[str]:
        ids = self.running_ids()
        for exec_id in ids:
            self.stop(exec_id)
        return ids

    def as_command_runner(self, default_cwd: Path):
        """Adattatore per bridge_actions.CommandRunner: azioni e verifiche passano da qui e si fermano con exec_stop."""

        def runner(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float, shell_command: str | None = None) -> dict[str, Any]:
            args: dict[str, Any] = {"cwd": str(cwd), "full_env": env, "timeout_seconds": max(1, int(timeout))}
            if shell_command is not None:
                args["command"] = shell_command
            else:
                args["argv"] = argv
            return self.run(args, default_cwd)

        return runner
