"""Scoperta del software installato: cosa c'e' su questa macchina e dove si trova.

Il runtime non sa come si automatizza un programma: fornisce nome, versione, cartella ed eseguibile,
e l'agente ricava da li' l'interfaccia di scripting (riga di comando, API, plugin) da usare.
Fonti native per ogni sistema: registro di Windows, file .desktop su Linux, bundle .app su macOS.
"""

from __future__ import annotations

import configparser
import plistlib
import posixpath
import shlex
import shutil
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

App = dict[str, Any]

LINUX_DESKTOP_DIRS = [
    "/usr/share/applications", "/usr/local/share/applications", "/var/lib/snapd/desktop/applications",
    "/var/lib/flatpak/exports/share/applications", "~/.local/share/applications",
    "~/.local/share/flatpak/exports/share/applications",
]
MAC_APP_DIRS = ["/Applications", "/Applications/Utilities", "/System/Applications", "~/Applications"]


def _app(name: str, *, version: str | None = None, publisher: str | None = None, location: str | None = None,
         executable: str | None = None, source: str) -> App:
    return {"name": name.strip(), "version": version or None, "publisher": publisher or None,
            "location": location or None, "executable": executable or None, "source": source}


# ------------------------------------------------------------------ Windows


def _windows_registry() -> Iterator[App]:
    import winreg  # type: ignore[import-not-found]

    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    app_paths: dict[str, str] = {}
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for sub, value in _registry_subkeys(winreg, hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"):
            if value.get(""):
                app_paths[sub.lower()] = str(value[""]).strip('"')
    for hive, path in roots:
        for _sub, values in _registry_subkeys(winreg, hive, path):
            yield from parse_windows_uninstall_entry(values, app_paths)


def _registry_subkeys(winreg: Any, hive: Any, path: str) -> Iterator[tuple[str, dict[str, Any]]]:
    try:
        key = winreg.OpenKey(hive, path)
    except OSError:
        return
    with key:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(key, i)
            except OSError:
                return
            i += 1
            values: dict[str, Any] = {}
            try:
                with winreg.OpenKey(key, sub) as subkey:
                    j = 0
                    while True:
                        try:
                            name, value, _type = winreg.EnumValue(subkey, j)
                        except OSError:
                            break
                        values[name] = value
                        j += 1
            except OSError:
                continue
            yield sub, values


def parse_windows_uninstall_entry(values: dict[str, Any], app_paths: dict[str, str] | None = None) -> Iterator[App]:
    """Una voce di 'Uninstall' del registro; salta componenti di sistema e aggiornamenti."""
    name = values.get("DisplayName")
    if not name or values.get("SystemComponent") == 1 or values.get("ParentKeyName") or values.get("ReleaseType") in ("Update", "Hotfix"):
        return
    location = (values.get("InstallLocation") or "").strip().strip('"') or None
    executable = None
    icon = (values.get("DisplayIcon") or "").strip().strip('"')
    if icon:
        icon = icon.split(",")[0].strip().strip('"')
        if icon.lower().endswith(".exe"):
            executable = icon
    if executable is None and location and app_paths:
        loc = location.lower().rstrip("\\/")
        executable = next((p for p in app_paths.values() if p.lower().startswith(loc)), None)
    if location is None and executable:
        location = str(Path(executable).parent)
    yield _app(str(name), version=values.get("DisplayVersion"), publisher=values.get("Publisher"),
               location=location, executable=executable, source="registry")


# ------------------------------------------------------------------ Linux


def parse_desktop_entry(text: str, path: str = "") -> App | None:
    """Un file .desktop (Freedesktop): solo applicazioni visibili."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # type: ignore[assignment]
    try:
        parser.read_string(text)
    except configparser.Error:
        return None
    if not parser.has_section("Desktop Entry"):
        return None
    entry = parser["Desktop Entry"]
    if entry.get("Type", "Application") != "Application" or entry.get("NoDisplay", "false").lower() == "true" \
            or entry.get("Hidden", "false").lower() == "true" or not entry.get("Name"):
        return None
    executable = None
    if exec_line := entry.get("Exec"):
        try:
            parts = [p for p in shlex.split(exec_line) if not p.startswith("%")]
        except ValueError:
            parts = exec_line.split()
        if parts and parts[0] == "env":  # env VAR=1 programma ...
            parts = [p for p in parts[1:] if "=" not in p]
        if parts:
            executable = parts[0] if posixpath.isabs(parts[0]) else (shutil.which(parts[0]) or parts[0])
    # i file .desktop esistono solo su Linux/BSD: percorsi POSIX anche se analizzati altrove
    return _app(entry["Name"], version=entry.get("X-AppImage-Version") or None,
                location=entry.get("Path") or (posixpath.dirname(executable) if executable and posixpath.isabs(executable) else None),
                executable=executable, source=f"desktop:{path}" if path else "desktop")


def _linux_desktop(dirs: Iterable[str] = LINUX_DESKTOP_DIRS) -> Iterator[App]:
    for d in dirs:
        base = Path(d).expanduser()
        if not base.is_dir():
            continue
        for f in sorted(base.glob("*.desktop")):
            try:
                app = parse_desktop_entry(f.read_text(encoding="utf-8", errors="replace"), str(f))
            except OSError:
                continue
            if app:
                yield app


# ------------------------------------------------------------------ macOS


def parse_info_plist(data: bytes, bundle: Path) -> App | None:
    try:
        info = plistlib.loads(data)
    except Exception:
        return None
    name = info.get("CFBundleDisplayName") or info.get("CFBundleName") or bundle.stem
    exe = info.get("CFBundleExecutable")
    return _app(str(name), version=info.get("CFBundleShortVersionString") or info.get("CFBundleVersion"),
                publisher=info.get("CFBundleIdentifier"), location=str(bundle),
                executable=str(bundle / "Contents" / "MacOS" / exe) if exe else None, source="bundle")


def _mac_bundles(dirs: Iterable[str] = MAC_APP_DIRS) -> Iterator[App]:
    for d in dirs:
        base = Path(d).expanduser()
        if not base.is_dir():
            continue
        for bundle in sorted(base.glob("*.app")):
            plist = bundle / "Contents" / "Info.plist"
            try:
                app = parse_info_plist(plist.read_bytes(), bundle)
            except OSError:
                continue
            if app:
                yield app


# ------------------------------------------------------------------ strumento


def installed_apps() -> list[App]:
    if sys.platform == "win32":
        source: Iterable[App] = _windows_registry()
    elif sys.platform == "darwin":
        source = _mac_bundles()
    else:
        source = _linux_desktop()
    seen: dict[tuple[str, str | None], App] = {}
    for app in source:
        key = (app["name"].lower(), app["version"])
        if key not in seen or (app["executable"] and not seen[key]["executable"]):
            seen[key] = app
    return sorted(seen.values(), key=lambda a: a["name"].lower())


def apps_list(args: dict[str, Any]) -> dict[str, Any]:
    needle = (args.get("name_contains") or "").lower()
    limit = args.get("limit", 200)
    apps = [a for a in installed_apps() if not needle or needle in a["name"].lower()
            or (a["executable"] and needle in Path(a["executable"]).name.lower())]
    names = list(args.get("programs", []))
    if needle and needle not in names:  # un programma portatile nel PATH non e' "installato" ma c'e'
        names.append(needle)
    programs = [{"name": name, "path": shutil.which(name)} for name in names]
    return {"apps": apps[:limit], "truncated": len(apps) > limit, "programs": programs}
