"""Dynamic Action Engine: crea, verifica, registra ed esegue le azioni.

Le esecuzioni passano da un ``CommandRunner`` iniettato: nel runtime e' lo stesso
registro dei comandi di exec_run, cosi' lo stop ferma anche azioni e verifiche.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import psutil
from bridge_contracts import MANIFEST_FILENAME, ContractViolation, make_event, validate_action_manifest
from jsonschema import Draft202012Validator
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from .store import ActionError, ActionStore, Verification, now

EXCERPT_CHARS = 8000
_BOOTSTRAP = Path(__file__).with_name("_bootstrap.py")


class CommandRunner(Protocol):
    def __call__(
        self, argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float, shell_command: str | None = None
    ) -> dict[str, Any]:
        """Esegue argv (o shell_command nella shell di sistema) e restituisce
        {'reason': 'exited'|'timeout'|'stopped'|'failed_to_start', 'exit_code', 'stdout', 'stderr'}."""
        ...


def _kill_tree(pid: int) -> None:
    try:
        root = psutil.Process(pid)
        procs = [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        return
    for p in procs:
        try:
            p.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=5)


def subprocess_runner(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float, shell_command: str | None = None) -> dict[str, Any]:
    """Runner autonomo, per la CLI e per usare l'engine fuori dal runtime."""
    kwargs: dict[str, Any] = {"cwd": cwd, "env": env, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(shell_command if shell_command is not None else argv, shell=shell_command is not None, **kwargs)
    except OSError as e:
        return {"reason": "failed_to_start", "exit_code": None, "stdout": "", "stderr": str(e)}
    try:
        out, err = proc.communicate(timeout=timeout)
        reason, code = "exited", proc.returncode
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        out, err = proc.communicate()
        reason, code = "timeout", None
    return {
        "reason": reason,
        "exit_code": code,
        "stdout": out.decode("utf-8", errors="replace"),
        "stderr": err.decode("utf-8", errors="replace"),
    }


def current_os() -> str:
    return "windows" if sys.platform == "win32" else "macos" if sys.platform == "darwin" else "linux"


def _excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    return text if len(text) <= limit else f"... [{len(text) - limit} caratteri omessi]\n" + text[-limit:]


def _uv() -> str:
    try:
        from uv import find_uv_bin

        return find_uv_bin()
    except (ImportError, FileNotFoundError):
        exe = shutil.which("uv")
        if exe is None:
            raise ActionError("uv non trovato: serve per gli ambienti isolati delle azioni") from None
        return exe


def _venv_bin(env_dir: Path) -> Path:
    return env_dir / ("Scripts" if sys.platform == "win32" else "bin")


def _venv_python(env_dir: Path) -> Path:
    return _venv_bin(env_dir) / ("python.exe" if sys.platform == "win32" else "python")


def _schema_errors(schema: dict[str, Any], instance: Any) -> list[str]:
    return [f"{'/'.join(map(str, e.absolute_path)) or '<radice>'}: {e.message}" for e in Draft202012Validator(schema).iter_errors(instance)]


def _version_satisfies(version: str, constraint: str) -> bool:
    try:
        return SpecifierSet(constraint).contains(Version(version), prereleases=True)
    except (InvalidSpecifier, InvalidVersion):
        return False


class ActionEngine:
    def __init__(
        self,
        store: ActionStore,
        runner: CommandRunner = subprocess_runner,
        *,
        machine_id: str | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        workdir: Path | None = None,
    ):
        """``workdir``: cartella corrente delle esecuzioni (action_run), cosi' i percorsi relativi nei
        parametri valgono come per gli altri strumenti della macchina. Senza, la cartella dell'azione."""
        self.store = store
        self.runner = runner
        self.workdir = workdir
        self.machine_id = machine_id or socket.gethostname()
        self.on_event = on_event

    def _emit(self, type_: str, data: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(make_event(type_, data, source=f"bridge://runtime/{self.machine_id}"))

    # ------------------------------------------------------------------ dipendenze

    def _missing_action_deps(self, manifest: dict[str, Any]) -> list[str]:
        missing = []
        for dep in manifest["dependencies"].get("actions", []):
            ok = any(
                status == "registered" and _version_satisfies(v, dep["version"])
                for v, status in self.store.versions(dep["id"])
            )
            if not ok:
                missing.append(f"{dep['id']} {dep['version']}")
        return missing

    def _missing_system_deps(self, manifest: dict[str, Any]) -> list[str]:
        return [name for name in manifest["dependencies"].get("system", []) if shutil.which(name) is None]

    def ensure_env(self, action_id: str, version: str, timeout: float = 900) -> Path:
        """Ambiente Python isolato della versione, ricreato se le dipendenze cambiano."""
        manifest = self.store.manifest(action_id, version)
        deps = sorted(manifest["dependencies"].get("python", []))
        fingerprint = hashlib.sha256(json.dumps([sys.version, deps]).encode()).hexdigest()
        env_dir = self.store.env_dir(action_id, version)
        marker = env_dir / ".bridge-env"
        if marker.is_file() and marker.read_text(encoding="utf-8") == fingerprint and _venv_python(env_dir).exists():
            return env_dir
        if env_dir.exists():
            shutil.rmtree(env_dir)
        env_dir.parent.mkdir(parents=True, exist_ok=True)
        uv = _uv()
        base_env = {**os.environ}
        base_env.pop("VIRTUAL_ENV", None)
        steps = [[uv, "venv", "--quiet", "--python", sys.executable, str(env_dir)]]
        if deps:
            steps.append([uv, "pip", "install", "--quiet", "--python", str(_venv_python(env_dir)), *deps])
        for argv in steps:
            r = self.runner(argv, cwd=self.store.root, env=base_env, timeout=timeout)
            if r["reason"] != "exited" or r["exit_code"] != 0:
                shutil.rmtree(env_dir, ignore_errors=True)
                raise ActionError(
                    f"preparazione dell'ambiente fallita ({r['reason']}, codice {r['exit_code']}):\n{_excerpt(r['stderr'] or r['stdout'])}"
                )
        marker.write_text(fingerprint, encoding="utf-8")
        return env_dir

    def _action_env(self, action_dir: Path, env_dir: Path) -> dict[str, str]:
        env = {**os.environ}
        env["VIRTUAL_ENV"] = str(env_dir)
        env["PATH"] = str(_venv_bin(env_dir)) + os.pathsep + env.get("PATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        env["BRIDGE_ACTION_DIR"] = str(action_dir)
        env["BRIDGE_ACTIONS_STORE"] = str(self.store.root)
        env["BRIDGE_PYTHON"] = sys.executable
        return env

    # ------------------------------------------------------------------ strumenti

    def create(self, manifest: dict[str, Any], files: dict[str, str]) -> dict[str, Any]:
        path = self.store.put_draft(manifest, files)
        warnings = []
        if missing := self._missing_action_deps(manifest):
            warnings.append("azioni dipendenti non registrate: " + ", ".join(missing))
        if missing := self._missing_system_deps(manifest):
            warnings.append("programmi non trovati su questa macchina: " + ", ".join(missing))
        if current_os() not in manifest["compatibility"]["os"]:
            warnings.append(f"l'azione non dichiara compatibilita' con {current_os()}")
        try:
            self.store.index_embedding(manifest["id"], manifest["version"])
        except Exception as e:  # la ricerca testuale resta disponibile
            warnings.append(f"embedding non calcolato: {type(e).__name__}: {e}")
        self._emit("bridge.action.created", {"action_id": manifest["id"], "version": manifest["version"]})
        return {"id": manifest["id"], "version": manifest["version"], "status": "draft", "path": str(path), "warnings": warnings}

    def test(self, action_id: str, version: str) -> dict[str, Any]:
        if self.store.status(action_id, version) is None:
            raise ActionError(f"azione {action_id} {version} inesistente")
        manifest = self.store.manifest(action_id, version)
        action_dir = self.store.action_dir(action_id, version)
        os_name = current_os()
        problems = []
        if os_name not in manifest["compatibility"]["os"]:
            problems.append(f"l'azione non dichiara compatibilita' con {os_name}")
        if missing := self._missing_system_deps(manifest):
            problems.append("programmi mancanti: " + ", ".join(missing))
        if missing := self._missing_action_deps(manifest):
            problems.append("azioni dipendenti non registrate: " + ", ".join(missing))

        exit_code: int | None = None
        if problems:
            passed, output = False, "\n".join(problems)
        else:
            try:
                env_dir = self.ensure_env(action_id, version)
            except ActionError as e:
                passed, output = False, str(e)
            else:
                command = manifest["verification"]["command"]
                r = self.runner(
                    [],
                    cwd=action_dir,
                    env=self._action_env(action_dir, env_dir),
                    timeout=manifest["verification"].get("timeout_seconds", 600),
                    shell_command=command,
                )
                exit_code = r["exit_code"]
                passed = r["reason"] == "exited" and exit_code == 0
                output = f"[{r['reason']}, codice {exit_code}]\n{r['stdout']}\n{r['stderr']}".strip()

        verification = Verification(self.machine_id, os_name, passed, exit_code, _excerpt(output), now())
        self.store.record_verification(action_id, version, verification)
        self._emit("bridge.action.verified", {
            "action_id": action_id, "version": version, "passed": passed, "machine_id": self.machine_id,
            "os": os_name, "exit_code": exit_code, "output_excerpt": verification.output_excerpt,
        })
        result = {"id": action_id, "version": version, "passed": passed, "exit_code": exit_code,
                  "machine_id": self.machine_id, "os": os_name, "output": verification.output_excerpt}
        if not passed and self.store.status(action_id, version) == "draft":
            result["output"] += (
                f"\n\n[verifica eseguita sui file dell'azione in {self.store.action_dir(action_id, version)}: "
                "per correggere questa bozza richiama action_create con lo stesso id e la stessa versione e i file "
                "corretti; i file nel workspace non cambiano l'azione. I pacchetti Python che il codice importa vanno "
                "elencati in dependencies.python del manifest: il Bridge li installa nell'ambiente isolato dell'azione]"
            )
        return result

    def register(self, action_id: str, version: str) -> dict[str, Any]:
        status = self.store.status(action_id, version)
        if status is None:
            raise ActionError(f"azione {action_id} {version} inesistente")
        if status != "registered":
            self.store.mark_registered(action_id, version)
            self._emit("bridge.action.registered", {"action_id": action_id, "version": version})
        return {"id": action_id, "version": version, "status": "registered"}

    def get(self, action_id: str, version: str | None = None) -> dict[str, Any]:
        version = self.store.resolve(action_id, version)
        return {
            "id": action_id,
            "version": version,
            "status": self.store.status(action_id, version),
            "manifest": self.store.manifest(action_id, version),
            "files": self.store.files(action_id, version),
            "verifications": [v.__dict__ for v in self.store.verifications(action_id, version)],
            "versions": [{"version": v, "status": s} for v, s in self.store.versions(action_id)],
        }

    # ------------------------------------------------------------------ repository condiviso tra macchine

    def export(self, action_id: str, version: str | None = None) -> dict[str, Any]:
        """Pacchetto completo di una versione (manifest e file di testo), per installarla su un'altra macchina."""
        version = self.store.resolve(action_id, version)
        root = self.store.action_dir(action_id, version)
        files: dict[str, str] = {}
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root).as_posix()
            if not p.is_file() or "__pycache__" in p.parts or rel == MANIFEST_FILENAME:
                continue
            try:
                files[rel] = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue  # i file binari prodotti dalle esecuzioni non fanno parte del pacchetto
        return {"id": action_id, "version": version, "status": self.store.status(action_id, version),
                "manifest": self.store.manifest(action_id, version), "files": files}

    def install(self, manifest: dict[str, Any], files: dict[str, str], status: str) -> dict[str, Any]:
        """Copia locale di una versione del repository condiviso. Una versione gia' registrata qui non cambia."""
        action_id, version = manifest["id"], manifest["version"]
        current = self.store.status(action_id, version)
        if current != "registered":
            self.store.put_draft(manifest, files)
            if status == "registered":
                self.store.mark_registered(action_id, version, require_verification=False)
        return {"id": action_id, "version": version, "status": self.store.status(action_id, version), "changed": current != "registered"}

    def record(self, action_id: str, version: str, verification: dict[str, Any]) -> dict[str, Any]:
        """Registra nel repository l'esito di una verifica eseguita su un'altra macchina."""
        if self.store.status(action_id, version) is None:
            raise ActionError(f"azione {action_id} {version} inesistente")
        v = Verification(verification["machine_id"], verification["os"], bool(verification["passed"]),
                         verification.get("exit_code"), _excerpt(verification.get("output", "")), now())
        self.store.record_verification(action_id, version, v)
        self._emit("bridge.action.verified", {
            "action_id": action_id, "version": version, "passed": v.passed, "machine_id": v.machine_id,
            "os": v.os, "exit_code": v.exit_code, "output_excerpt": v.output_excerpt,
        })
        return {"id": action_id, "version": version, "recorded": True}

    def list_registered(self) -> dict[str, Any]:
        return {"actions": [
            {"id": a["id"], "version": a["version"], "description": a["manifest"]["description"],
             "parameters": a["manifest"]["parameters"], "compatibility": a["manifest"]["compatibility"]}
            for a in self.store.registered()
        ]}

    def search(self, query: str, limit: int = 10, include_drafts: bool = False) -> dict[str, Any]:
        return {"results": self.store.search(query, limit, include_drafts)}

    def run(self, action_id: str, parameters: dict[str, Any], version: str | None = None, timeout: float = 600) -> dict[str, Any]:
        version = self.store.resolve(action_id, version)
        manifest = self.store.manifest(action_id, version)
        errors = _schema_errors(manifest["parameters"], parameters)
        if errors:
            raise ActionError("parametri non validi per il contratto dell'azione:\n- " + "\n- ".join(errors))
        if current_os() not in manifest["compatibility"]["os"]:
            raise ActionError(f"{action_id} {version} non dichiara compatibilita' con {current_os()}")
        if missing := self._missing_system_deps(manifest):
            raise ActionError("programmi mancanti su questa macchina: " + ", ".join(missing))
        if missing := self._missing_action_deps(manifest):
            raise ActionError("azioni dipendenti non registrate: " + ", ".join(missing))

        action_dir = self.store.action_dir(action_id, version)
        env_dir = self.ensure_env(action_id, version)
        env = self._action_env(action_dir, env_dir)
        with tempfile.TemporaryDirectory(prefix="bridge-run-") as tmp:
            params_file = Path(tmp) / "parameters.json"
            result_file = Path(tmp) / "result.json"
            params_file.write_text(json.dumps(parameters, ensure_ascii=False), encoding="utf-8")
            env["BRIDGE_PARAMS_FILE"] = str(params_file)
            env["BRIDGE_RESULT_FILE"] = str(result_file)
            argv = self._argv(manifest, action_dir, env_dir, params_file, result_file)
            started = time.monotonic()
            r = self.runner(argv, cwd=self.workdir or action_dir, env=env, timeout=timeout)
            duration_ms = int((time.monotonic() - started) * 1000)
            if r["reason"] != "exited" or r["exit_code"] != 0:
                raise ActionError(
                    f"{action_id} {version} non e' terminata correttamente ({r['reason']}, codice {r['exit_code']}):\n"
                    f"{_excerpt(r['stderr'] or r['stdout'])}"
                )
            if not result_file.is_file():
                raise ActionError(f"{action_id} {version} non ha scritto il risultato in BRIDGE_RESULT_FILE:\n{_excerpt(r['stdout'])}")
            try:
                result = json.loads(result_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError as e:
                raise ActionError(f"risultato non JSON: {e}") from None
        errors = _schema_errors(manifest["outputs"], result)
        if errors:
            raise ActionError("il risultato non rispetta il contratto 'outputs' dell'azione:\n- " + "\n- ".join(errors))
        return {
            "id": action_id,
            "version": version,
            "result": result,
            "stdout": _excerpt(r["stdout"]),
            "stderr": _excerpt(r["stderr"]),
            "duration_ms": duration_ms,
        }

    def _argv(self, manifest: dict[str, Any], action_dir: Path, env_dir: Path, params_file: Path, result_file: Path) -> list[str]:
        kind = manifest["kind"]
        entry, _, func = manifest["entrypoint"].partition(":")
        script = str(action_dir / entry)
        if kind == "python":
            py = str(_venv_python(env_dir))
            if func:
                return [py, str(_BOOTSTRAP), str(action_dir), entry, func, str(params_file), str(result_file)]
            return [py, script]
        if kind == "powershell":
            exe = shutil.which("pwsh") or shutil.which("powershell")
            if exe is None:
                raise ActionError("PowerShell non trovato su questa macchina")
            return [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script]
        if kind == "shell":
            exe = shutil.which("bash") or shutil.which("sh")
            if exe is None:
                raise ActionError("nessuna shell POSIX su questa macchina")
            return [exe, script]
        if kind == "node":
            exe = shutil.which("node")
            if exe is None:
                raise ActionError("node non trovato su questa macchina")
            return [exe, script]
        if kind == "executable":
            return [script]
        raise ActionError(f"le azioni di tipo {kind} saranno eseguibili dalla Fase 3 (Computer Use)")


def validate_or_raise(manifest: dict[str, Any]) -> None:
    errors = validate_action_manifest(manifest)
    if errors:
        raise ContractViolation("manifest", errors)
