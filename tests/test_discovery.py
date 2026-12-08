"""Scoperta del software installato: parser sui formati nativi e chiamata reale sulla macchina dei test."""

from __future__ import annotations

import os
import plistlib
import sys
from pathlib import Path

import pytest

from bridge_runtime.discovery import apps_list, parse_desktop_entry, parse_info_plist, parse_windows_uninstall_entry


def test_desktop_entry() -> None:
    app = parse_desktop_entry(
        "[Desktop Entry]\nType=Application\nName=Blender\nExec=/opt/blender/blender %f\nIcon=blender\n", "/usr/share/applications/blender.desktop")
    assert app == {"name": "Blender", "version": None, "publisher": None, "location": "/opt/blender",
                   "executable": "/opt/blender/blender", "source": "desktop:/usr/share/applications/blender.desktop"}
    assert parse_desktop_entry("[Desktop Entry]\nType=Application\nName=Nascosta\nNoDisplay=true\nExec=x\n") is None
    assert parse_desktop_entry("[Desktop Entry]\nType=Link\nName=Sito\n") is None
    assert parse_desktop_entry("non e' un file desktop") is None
    env = parse_desktop_entry("[Desktop Entry]\nName=App\nExec=env GDK_BACKEND=x11 /usr/bin/app --flag\n")
    assert env and env["executable"] == "/usr/bin/app"


def test_windows_uninstall_entry() -> None:
    values = {"DisplayName": "Blender 4.2 LTS", "DisplayVersion": "4.2.3", "Publisher": "Blender Foundation",
              "InstallLocation": r"C:\Program Files\Blender Foundation\Blender 4.2\\",
              "DisplayIcon": r"C:\Program Files\Blender Foundation\Blender 4.2\blender-launcher.exe,0"}
    [app] = parse_windows_uninstall_entry(values)
    assert app["name"] == "Blender 4.2 LTS" and app["version"] == "4.2.3" and app["publisher"] == "Blender Foundation"
    assert app["executable"] == r"C:\Program Files\Blender Foundation\Blender 4.2\blender-launcher.exe"
    assert list(parse_windows_uninstall_entry({"DisplayName": "KB123", "ReleaseType": "Update"})) == []
    assert list(parse_windows_uninstall_entry({"DisplayName": "Runtime", "SystemComponent": 1})) == []
    # senza icona, l'eseguibile si ricava da 'App Paths' nella cartella d'installazione
    [app] = parse_windows_uninstall_entry({"DisplayName": "Editor", "InstallLocation": r"D:\Tools\Editor"},
                                          {"editor.exe": r"D:\Tools\Editor\editor.exe"})
    assert app["executable"] == r"D:\Tools\Editor\editor.exe"


def test_info_plist(tmp_path: Path) -> None:
    data = plistlib.dumps({"CFBundleName": "Blender", "CFBundleShortVersionString": "4.2.3",
                           "CFBundleIdentifier": "org.blenderfoundation.blender", "CFBundleExecutable": "Blender"})
    app = parse_info_plist(data, tmp_path / "Blender.app")
    assert app and app["version"] == "4.2.3" and app["executable"].endswith(str(Path("Blender.app") / "Contents" / "MacOS" / "Blender"))


def test_apps_list_on_this_machine() -> None:
    result = apps_list({"programs": [Path(sys.executable).name, "programma-che-non-esiste-xyz"], "limit": 5})
    assert len(result["apps"]) <= 5
    for app in result["apps"]:
        assert app["name"] and app["source"]
    found, missing = result["programs"]
    assert missing["path"] is None
    assert found["path"] is None or Path(found["path"]).exists()
    if sys.platform == "win32":
        # su Windows il registro ha sempre programmi installati (anche sui runner della CI)
        assert result["apps"], "nessuna applicazione trovata nel registro"


def test_name_filter_also_finds_portable_programs_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # un programma scompattato (es. Blender da archivio) non e' nel registro ne' nei .desktop: basta il PATH
    exe = tmp_path / ("strumentoportatile.exe" if sys.platform == "win32" else "strumentoportatile")
    exe.write_text("", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    result = apps_list({"name_contains": "strumentoportatile"})
    assert [p["name"] for p in result["programs"]] == ["strumentoportatile"]
    assert result["programs"][0]["path"] and Path(result["programs"][0]["path"]).samefile(exe)
