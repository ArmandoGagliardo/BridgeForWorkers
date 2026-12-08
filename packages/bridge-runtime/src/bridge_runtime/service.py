"""Il runtime come servizio dell'utente: parte al login, si riavvia se cade, si ricollega da solo.

``python -m bridge_runtime service install --connect URL --token T [--name N]``

- Windows: attivita' pianificata all'accesso dell'utente (Utilita' di pianificazione). Gira nella sessione
  dell'utente, quindi vede il desktop e le applicazioni: un servizio di Windows non potrebbe.
- Linux: unita' systemd dell'utente (``systemctl --user``). Per partire anche senza login:
  ``loginctl enable-linger``.
- macOS: LaunchAgent dell'utente (``launchctl``), che come su Windows vede la sessione grafica.

Il token non finisce nella riga di comando del servizio: sta in ``<data>/connection.json``, leggibile
solo dall'utente, e il runtime lo legge con ``--config``.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import plistlib
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

DEFAULT_NAME = "bridge-runtime"
CONNECTION_FILE = "connection.json"
LOG_FILE = "runtime.log"


def save_connection(data_dir: Path, server: str, token: str, name: str | None) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / CONNECTION_FILE
    payload = {"server": server, "token": token} | ({"name": name} if name else {})
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    if os.name == "posix":
        os.chmod(path, 0o600)
    return path


def load_connection(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("server") or not data.get("token"):
        raise ValueError(f"{path}: servono 'server' e 'token'")
    return data


def python_for_service(platform: str, executable: str = sys.executable) -> str:
    """Su Windows ``pythonw.exe`` (accanto a python.exe) evita la finestra della console."""
    if platform == "win32":
        exe = Path(executable)
        windowless = exe.with_name("pythonw.exe")
        if exe.name.lower() == "python.exe" and windowless.exists():
            return str(windowless)
    return executable


@dataclass
class Service:
    platform: str
    name: str
    command: list[str]
    data_dir: Path
    files: dict[Path, str] = field(default_factory=dict)  # file da scrivere -> contenuto
    install_steps: list[list[str]] = field(default_factory=list)
    uninstall_steps: list[list[str]] = field(default_factory=list)
    status_step: list[str] = field(default_factory=list)


def runtime_command(platform: str, data_dir: Path, workspace: Path | None, executable: str = sys.executable) -> list[str]:
    cmd = [python_for_service(platform, executable), "-m", "bridge_runtime",
           "--config", str(data_dir / CONNECTION_FILE), "--data", str(data_dir), "--log-file", str(data_dir / LOG_FILE)]
    if workspace is not None:
        cmd += ["--workspace", str(workspace)]
    return cmd


# -- Windows ------------------------------------------------------------------------------------

def windows_task_xml(command: list[str], user: str, description: str) -> str:
    args = subprocess.list2cmdline(command[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{escape(description)}</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><UserId>{escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
    <StartWhenAvailable>true</StartWhenAvailable>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{escape(command[0])}</Command><Arguments>{escape(args)}</Arguments></Exec>
  </Actions>
</Task>
"""


def windows_user() -> str:
    domain = os.environ.get("USERDOMAIN")
    user = os.environ.get("USERNAME") or getpass.getuser()
    return f"{domain}\\{user}" if domain else user


def windows_service(name: str, command: list[str], data_dir: Path, user: str | None = None) -> Service:
    xml_path = data_dir / f"{name}.task.xml"
    svc = Service("win32", name, command, data_dir)
    svc.files[xml_path] = windows_task_xml(command, user or windows_user(), "Bridge Execution Runtime")
    svc.install_steps = [
        ["schtasks", "/Create", "/F", "/TN", name, "/XML", str(xml_path)],
        ["schtasks", "/Run", "/TN", name],
    ]
    svc.uninstall_steps = [["schtasks", "/End", "/TN", name], ["schtasks", "/Delete", "/F", "/TN", name]]
    svc.status_step = ["schtasks", "/Query", "/TN", name, "/V", "/FO", "LIST"]
    return svc


# -- Linux ---------------------------------------------------------------------------------------

def systemd_unit(command: list[str], description: str) -> str:
    return f"""[Unit]
Description={description}
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={shlex.join(command)}
Restart=always
RestartSec=5
# 2 = token rifiutato dal server: riprovare non serve
RestartPreventExitStatus=2

[Install]
WantedBy=default.target
"""


def linux_service(name: str, command: list[str], data_dir: Path, config_home: Path | None = None) -> Service:
    base = config_home or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    unit = base / "systemd" / "user" / f"{name}.service"
    svc = Service("linux", name, command, data_dir)
    svc.files[unit] = systemd_unit(command, "Bridge Execution Runtime")
    svc.install_steps = [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", f"{name}.service"]]
    svc.uninstall_steps = [["systemctl", "--user", "disable", "--now", f"{name}.service"]]
    svc.status_step = ["systemctl", "--user", "status", "--no-pager", f"{name}.service"]
    return svc


# -- macOS ---------------------------------------------------------------------------------------

def launchd_plist(label: str, command: list[str], log: Path) -> str:
    return plistlib.dumps({
        "Label": label,
        "ProgramArguments": command,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ProcessType": "Interactive",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }).decode("utf-8")


def macos_service(name: str, command: list[str], data_dir: Path, home: Path | None = None) -> Service:
    label = f"io.bridge.{name}"
    plist = (home or Path.home()) / "Library" / "LaunchAgents" / f"{label}.plist"
    domain = f"gui/{os.getuid()}" if hasattr(os, "getuid") else "gui/501"
    svc = Service("darwin", name, command, data_dir)
    svc.files[plist] = launchd_plist(label, command, data_dir / LOG_FILE)
    svc.install_steps = [["launchctl", "bootout", f"{domain}/{label}"], ["launchctl", "bootstrap", domain, str(plist)]]
    svc.uninstall_steps = [["launchctl", "bootout", f"{domain}/{label}"]]
    svc.status_step = ["launchctl", "print", f"{domain}/{label}"]
    return svc


def build(platform: str, name: str, data_dir: Path, workspace: Path | None) -> Service:
    command = runtime_command(platform, data_dir, workspace)
    if platform == "win32":
        return windows_service(name, command, data_dir)
    if platform == "darwin":
        return macos_service(name, command, data_dir)
    return linux_service(name, command, data_dir)


# -- comandi -------------------------------------------------------------------------------------

def _run(step: list[str], *, check: bool) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(step, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(step)} ha fallito ({result.returncode}): {(result.stderr or result.stdout).strip()}")
    return result


def install(svc: Service, *, dry_run: bool = False) -> None:
    for path, content in svc.files.items():
        print(f"# {path}\n{content}" if dry_run else f"scritto {path}")
        if not dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            if svc.platform == "win32":
                path.write_text(content, encoding="utf-16")
            else:
                path.write_text(content, encoding="utf-8")
    for i, step in enumerate(svc.install_steps):
        print("$ " + " ".join(step))
        if not dry_run:
            # su macOS il primo passo toglie una versione precedente: puo' non esserci
            _run(step, check=not (svc.platform == "darwin" and i == 0))


def uninstall(svc: Service) -> None:
    for step in svc.uninstall_steps:
        print("$ " + " ".join(step))
        _run(step, check=False)  # se e' gia' fermo o assente va bene lo stesso
    for path in svc.files:
        if path.exists():
            path.unlink()
            print(f"rimosso {path}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="bridge-runtime service",
                                     description="Installa il runtime come servizio dell'utente (parte al login).")
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("install", "uninstall", "status"):
        p = sub.add_parser(action)
        p.add_argument("--service-name", default=DEFAULT_NAME, help=f"nome del servizio (default: {DEFAULT_NAME})")
        p.add_argument("--data", type=Path, default=None, help="dati del Bridge (default: ~/.bridge)")
        if action == "install":
            p.add_argument("--connect", metavar="URL", required=True, help="es. ws://server:8780/api/machines/connect")
            p.add_argument("--token", required=True, help="token di abbinamento dato dal server")
            p.add_argument("--name", default=None, help="nome della macchina (default: hostname)")
            p.add_argument("--workspace", type=Path, default=None, help="cartella di lavoro (default: ~/BridgeWorkspace)")
            p.add_argument("--dry-run", action="store_true", help="mostra file e comandi senza cambiare nulla")
    args = parser.parse_args(argv)

    from .server import default_data_dir

    data_dir = (args.data or default_data_dir()).expanduser().resolve()
    workspace = getattr(args, "workspace", None)
    svc = build(sys.platform, args.service_name, data_dir, workspace.expanduser().resolve() if workspace else None)
    try:
        if args.action == "install":
            if args.dry_run:
                print(f"# {data_dir / CONNECTION_FILE} (server, token, nome)")
            else:
                print(f"scritto {save_connection(data_dir, args.connect, args.token, args.name)}")
            install(svc, dry_run=args.dry_run)
            if not args.dry_run:
                print(f"servizio {svc.name} installato e avviato; log in {data_dir / LOG_FILE}")
        elif args.action == "uninstall":
            uninstall(svc)
        else:
            result = _run(svc.status_step, check=False)
            print(result.stdout or result.stderr)
            return result.returncode
    except (RuntimeError, OSError) as e:
        print(f"bridge-runtime service: {e}", file=sys.stderr)
        return 1
    return 0


__all__ = ["build", "install", "load_connection", "main", "save_connection", "uninstall"]
