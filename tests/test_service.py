"""Fase 2.5: il runtime installabile come servizio dell'utente su Windows, Linux e macOS.

I file di servizio si controllano per tutti e tre i sistemi; l'installazione vera si fa sul sistema
dove gira il test (Utilita' di pianificazione su Windows, systemd --user su Linux) e il runtime
installato deve collegarsi davvero a un Bridge Server e sparire quando lo si disinstalla.
"""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from bridge_runtime import service
from test_remote import LiveServer
from test_server import ScriptedModel

TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


def test_service_command_never_carries_the_token(tmp_path: Path) -> None:
    for platform in ("win32", "linux", "darwin"):
        svc = service.build(platform, "bridge-runtime", tmp_path / "data", tmp_path / "ws")
        cmd = svc.command
        assert cmd[1:3] == ["-m", "bridge_runtime"]
        assert cmd[cmd.index("--config") + 1] == str(tmp_path / "data" / "connection.json")
        assert cmd[cmd.index("--workspace") + 1] == str(tmp_path / "ws")
        assert "--token" not in cmd and "--log-file" in cmd
        assert len(svc.files) == 1 and svc.install_steps and svc.uninstall_steps and svc.status_step


def test_windows_task_runs_at_logon_in_the_user_session(tmp_path: Path) -> None:
    cmd = [r"C:\Program Files\Py\pythonw.exe", "-m", "bridge_runtime", "--data", r"C:\Users\a b\.bridge"]
    svc = service.windows_service("bridge-runtime", cmd, tmp_path, user=r"PC\anna")
    root = ET.fromstring(next(iter(svc.files.values())).encode("utf-16"))
    assert root.find("t:Triggers/t:LogonTrigger/t:UserId", TASK_NS).text == r"PC\anna"
    assert root.find("t:Principals/t:Principal/t:LogonType", TASK_NS).text == "InteractiveToken"
    assert root.find("t:Settings/t:ExecutionTimeLimit", TASK_NS).text == "PT0S"  # nessun limite di durata
    assert root.find("t:Actions/t:Exec/t:Command", TASK_NS).text == cmd[0]
    assert root.find("t:Actions/t:Exec/t:Arguments", TASK_NS).text == r'-m bridge_runtime --data "C:\Users\a b\.bridge"'
    assert svc.install_steps[0][:2] == ["schtasks", "/Create"]


def test_systemd_unit_restarts_except_when_the_token_is_refused(tmp_path: Path) -> None:
    cmd = ["/opt/py/bin/python", "-m", "bridge_runtime", "--data", "/home/a b/.bridge"]
    svc = service.linux_service("bridge-runtime", cmd, tmp_path, config_home=tmp_path / "cfg")
    unit_path, unit = next(iter(svc.files.items()))
    assert unit_path == tmp_path / "cfg" / "systemd" / "user" / "bridge-runtime.service"
    assert "ExecStart=/opt/py/bin/python -m bridge_runtime --data '/home/a b/.bridge'" in unit
    assert "Restart=always" in unit and "RestartPreventExitStatus=2" in unit
    assert "WantedBy=default.target" in unit


def test_launch_agent_keeps_the_runtime_alive(tmp_path: Path) -> None:
    cmd = ["/usr/local/bin/python3", "-m", "bridge_runtime"]
    svc = service.macos_service("bridge-runtime", cmd, tmp_path / "data", home=tmp_path)
    plist_path, text = next(iter(svc.files.items()))
    assert plist_path == tmp_path / "Library" / "LaunchAgents" / "io.bridge.bridge-runtime.plist"
    plist = plistlib.loads(text.encode("utf-8"))
    assert plist["ProgramArguments"] == cmd and plist["RunAtLoad"] is True
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["StandardErrorPath"] == str(tmp_path / "data" / "runtime.log")


def test_connection_file_is_private(tmp_path: Path) -> None:
    path = service.save_connection(tmp_path, "ws://s/api/machines/connect", "bft_x", "officina")
    assert service.load_connection(path) == {"server": "ws://s/api/machines/connect", "token": "bft_x", "name": "officina"}
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    path.write_text(json.dumps({"server": "ws://s"}), encoding="utf-8")
    with pytest.raises(ValueError):
        service.load_connection(path)


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    out = subprocess.run(
        [sys.executable, "-m", "bridge_runtime", "service", "install", "--dry-run", "--service-name", "bridge-dry",
         "--connect", "ws://s/api/machines/connect", "--token", "bft_segreto", "--data", str(tmp_path / "data")],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert "bridge-dry" in out.stdout and "bft_segreto" not in out.stdout
    assert not (tmp_path / "data").exists()


async def test_runtime_reads_server_and_token_from_config(tmp_path: Path) -> None:
    async with LiveServer(tmp_path, ScriptedModel([])) as srv:
        config = service.save_connection(tmp_path / "officina-data", srv.ws_url, await srv.token(), "officina")
        log = tmp_path / "officina-data" / "runtime.log"
        proc = subprocess.Popen(
            [sys.executable, "-m", "bridge_runtime", "--config", str(config), "--log-file", str(log),
             "--workspace", str(tmp_path / "officina-ws"), "--data", str(tmp_path / "officina-data")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        srv.runtimes.append(proc)
        await srv.wait_machines({"server", "officina"})
    assert log.is_file()


def _service_manager_available() -> str | None:
    if sys.platform == "win32":
        return None if shutil.which("schtasks") else "schtasks non disponibile"
    if sys.platform.startswith("linux"):
        if not shutil.which("systemctl"):
            return "systemctl non disponibile"
        probe = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True)
        return None if probe.returncode == 0 else f"systemd --user non disponibile: {probe.stderr.strip()}"
    return "installazione reale verificata solo su Windows e Linux"


async def _wait(srv: LiveServer, names: set[str], timeout: float, log: Path) -> None:
    deadline = time.monotonic() + timeout
    while {m["name"] for m in (await srv.http.get("/api/machines")).json()["machines"]} != names:
        if time.monotonic() > deadline:
            detail = log.read_text(encoding="utf-8", errors="replace") if log.exists() else "nessun log"
            pytest.fail(f"macchine attese {names}; log del runtime:\n{detail}")
        await asyncio.sleep(0.2)


async def test_installed_service_connects_and_uninstall_disconnects(tmp_path: Path) -> None:
    reason = _service_manager_available()
    if reason:
        pytest.skip(reason)
    name = f"bridge-test-{uuid.uuid4().hex[:8]}"
    data = tmp_path / "svc-data"
    base = [sys.executable, "-m", "bridge_runtime", "service"]
    common = ["--service-name", name, "--data", str(data)]
    async with LiveServer(tmp_path, ScriptedModel([])) as srv:
        token = await srv.token()
        installed = subprocess.run(base + ["install", *common, "--connect", srv.ws_url, "--token", token, "--name", "servizio",
                                           "--workspace", str(tmp_path / "svc-ws")], capture_output=True, text=True, timeout=120)
        try:
            assert installed.returncode == 0, installed.stdout + installed.stderr
            await _wait(srv, {"server", "servizio"}, 90, data / "runtime.log")
            status = subprocess.run(base + ["status", *common], capture_output=True, text=True, timeout=60)
            assert status.returncode == 0, status.stdout + status.stderr
        finally:
            removed = subprocess.run(base + ["uninstall", *common], capture_output=True, text=True, timeout=120)
        assert removed.returncode == 0, removed.stdout + removed.stderr
        await _wait(srv, {"server"}, 60, data / "runtime.log")
