"""Descrizione della macchina per lo strumento env_info.

I parser delle fonti GPU sono funzioni pure, testabili senza l'hardware.
"""

from __future__ import annotations

import getpass
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import psutil

_GPU_QUERY_TIMEOUT_S = 10


def current_os() -> str:
    match sys.platform:
        case "win32":
            return "windows"
        case "darwin":
            return "macos"
        case _ if sys.platform.startswith("linux"):
            return "linux"
    raise RuntimeError(f"sistema operativo non supportato: {sys.platform}")


def parse_nvidia_smi(csv_text: str) -> list[dict[str, Any]]:
    """Output di: nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader,nounits"""
    gpus = []
    for line in csv_text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 3 or not parts[0]:
            continue
        name, mem, driver = parts
        gpus.append({
            "name": name,
            "memory_total_mb": int(mem) if mem.isdigit() else None,
            "driver_version": driver or None,
            "source": "nvidia-smi",
        })
    return gpus


def parse_win32_videocontroller(json_text: str) -> list[dict[str, Any]]:
    """Output di Get-CimInstance Win32_VideoController | Select Name,AdapterRAM,DriverVersion | ConvertTo-Json.

    AdapterRAM e' un uint32: oltre 4 GB non e' affidabile, quindi in quel caso si riporta null.
    """
    text = json_text.strip()
    if not text:
        return []
    data = json.loads(text)
    items = data if isinstance(data, list) else [data]
    gpus = []
    for item in items:
        if not isinstance(item, dict) or not item.get("Name"):
            continue
        ram = item.get("AdapterRAM")
        mem_mb = ram // (1024 * 1024) if isinstance(ram, int) and 0 < ram < 0xFFFFFFFF else None
        gpus.append({
            "name": str(item["Name"]),
            "memory_total_mb": mem_mb,
            "driver_version": str(item["DriverVersion"]) if item.get("DriverVersion") else None,
            "source": "win32_videocontroller",
        })
    return gpus


def parse_system_profiler(json_text: str) -> list[dict[str, Any]]:
    """Output di: system_profiler SPDisplaysDataType -json"""
    data = json.loads(json_text)
    gpus = []
    for item in data.get("SPDisplaysDataType", []):
        name = item.get("sppci_model") or item.get("_name")
        if not name:
            continue
        gpus.append({"name": str(name), "memory_total_mb": None, "driver_version": None, "source": "system_profiler"})
    return gpus


def _run(cmd: list[str]) -> str | None:
    exe = shutil.which(cmd[0])
    if exe is None:
        return None
    try:
        out = subprocess.run(
            [exe, *cmd[1:]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GPU_QUERY_TIMEOUT_S,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def detect_gpus(os_name: str) -> list[dict[str, Any]]:
    gpus: list[dict[str, Any]] = []
    out = _run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"])
    if out:
        gpus += parse_nvidia_smi(out)
    if os_name == "windows":
        out = _run([
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "Get-CimInstance Win32_VideoController | Select-Object Name,AdapterRAM,DriverVersion | ConvertTo-Json -Compress",
        ])
        if out:
            try:
                gpus += parse_win32_videocontroller(out)
            except json.JSONDecodeError:
                pass
    elif os_name == "macos":
        out = _run(["system_profiler", "SPDisplaysDataType", "-json"])
        if out:
            try:
                gpus += parse_system_profiler(out)
            except json.JSONDecodeError:
                pass
    return gpus


def _disks() -> list[dict[str, Any]]:
    disks = []
    for part in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except (PermissionError, OSError):
            continue
        disks.append({
            "mountpoint": part.mountpoint,
            "fstype": part.fstype,
            "total_bytes": usage.total,
            "free_bytes": usage.free,
        })
    return disks


def _user() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return os.environ.get("USERNAME") or os.environ.get("USER") or ""


def collect_env_info() -> dict[str, Any]:
    os_name = current_os()
    mem = psutil.virtual_memory()
    return {
        "hostname": socket.gethostname(),
        "os": os_name,
        "os_release": platform.release(),
        "os_version": platform.version(),
        "architecture": platform.machine(),
        "cpu_logical": psutil.cpu_count(logical=True),
        "cpu_physical": psutil.cpu_count(logical=False),
        "memory_total_bytes": mem.total,
        "memory_available_bytes": mem.available,
        "disks": _disks(),
        "gpus": detect_gpus(os_name),
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "user": _user(),
        "home": str(Path.home()),
    }
