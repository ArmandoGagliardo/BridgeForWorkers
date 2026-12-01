"""Primitive del runtime provate attraverso MCP, cosi' ogni output passa dalla validazione del contratto."""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest
from bridge_runtime.execution import ExecRegistry, truncate_middle
from bridge_runtime.server import build_server, machine_tools
from mcp import Client

WINDOWS = sys.platform == "win32"


def py(code: str) -> str:
    """Comando shell che esegue codice Python con l'interprete dei test, nella shell 'auto'."""
    exe = f'"{sys.executable}"'
    return f'& {exe} -c "{code}"' if WINDOWS else f'{exe} -c "{code}"'


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return tmp_path / "ws"


@pytest.fixture
def server(workspace: Path):
    return build_server(machine_tools(workspace, ExecRegistry()))


async def call(client: Client, name: str, args: dict) -> dict:
    result = await client.call_tool(name, args)
    assert not result.is_error, result.content[0].text
    return result.structured_content


async def call_error(client: Client, name: str, args: dict) -> str:
    result = await client.call_tool(name, args)
    assert result.is_error, result.structured_content
    return result.content[0].text


# --------------------------------------------------------------------------- exec


async def test_exec_run_captures_output_and_exit_code(server) -> None:
    async with Client(server) as client:
        r = await call(client, "exec_run", {"command": py("import sys; print('ciao'); print('errore', file=sys.stderr); sys.exit(3)")})
        assert r["reason"] == "exited"
        assert r["exit_code"] == 3
        assert r["stdout"].strip() == "ciao"
        assert r["stderr"].strip() == "errore"
        assert r["truncated"] is False


async def test_exec_run_utf8_output(server) -> None:
    async with Client(server) as client:
        r = await call(client, "exec_run", {"command": py("import sys; sys.stdout.buffer.write('perché è così\\n'.encode('utf-8'))")})
        assert r["stdout"].strip() == "perché è così"


async def test_exec_run_cwd_env_stdin(server, workspace: Path) -> None:
    async with Client(server) as client:
        (workspace / "sub").mkdir(parents=True)
        r = await call(client, "exec_run", {
            "command": py("import os, sys; print(os.getcwd()); print(os.environ['BRIDGE_TEST']); print(sys.stdin.read().upper())"),
            "cwd": "sub",
            "env": {"BRIDGE_TEST": "valore"},
            "stdin": "dati in ingresso",
        })
        lines = r["stdout"].splitlines()
        assert Path(lines[0]).resolve() == (workspace / "sub").resolve()
        assert lines[1] == "valore"
        assert lines[2] == "DATI IN INGRESSO"


async def test_exec_run_explicit_shell(server) -> None:
    async with Client(server) as client:
        if WINDOWS:
            r = await call(client, "exec_run", {"command": "echo ciao", "shell": "cmd"})
        else:
            r = await call(client, "exec_run", {"command": "echo ciao", "shell": "sh"})
        assert r["exit_code"] == 0 and r["stdout"].strip() == "ciao"


async def test_exec_run_missing_cwd_fails_to_start(server) -> None:
    async with Client(server) as client:
        r = await call(client, "exec_run", {"command": "echo x", "cwd": "non/esiste"})
        assert r["reason"] == "failed_to_start"
        assert r["exit_code"] is None
        assert "inesistente" in r["stderr"]


async def test_exec_run_timeout_kills_whole_tree(server, workspace: Path) -> None:
    async with Client(server) as client:
        pid_file = workspace / "child.pid"
        code = (
            "import subprocess, sys, time, pathlib; "
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
            f"pathlib.Path(r'{pid_file}').write_text(str(c.pid)); "
            "time.sleep(120)"
        )
        started = time.monotonic()
        r = await call(client, "exec_run", {"command": py(code), "timeout_seconds": 3})
        assert r["reason"] == "timeout"
        assert r["exit_code"] is None
        assert time.monotonic() - started < 30
        child = int(pid_file.read_text())
        assert _gone(child), f"il processo figlio {child} e' ancora vivo"


def _gone(pid: int, wait_s: float = 10) -> bool:
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.2)
    return False


async def test_exec_stop_interrupts_running_command(server) -> None:
    async with Client(server) as client:
        run = asyncio.create_task(client.call_tool("exec_run", {"command": py("import time; time.sleep(120)"), "exec_id": "lungo", "timeout_seconds": 120}))
        for _ in range(100):
            stopped = await call(client, "exec_stop", {"exec_id": "lungo"})
            if stopped["stopped"]:
                break
            await asyncio.sleep(0.1)
        assert stopped["stopped"] == ["lungo"]
        result = await asyncio.wait_for(run, timeout=30)
        assert result.structured_content["reason"] == "stopped"


async def test_exec_stop_all_and_unknown_id(server) -> None:
    async with Client(server) as client:
        assert (await call(client, "exec_stop", {"exec_id": "nessuno"}))["stopped"] == []
        assert (await call(client, "exec_stop", {"all": True}))["stopped"] == []
        assert "valid" in (await call_error(client, "exec_stop", {}))


async def test_exec_run_truncates_long_output(server) -> None:
    async with Client(server) as client:
        r = await call(client, "exec_run", {"command": py("print('x' * 300000)")})
        assert r["truncated"] is True
        assert len(r["stdout"]) < 110_000
        assert "caratteri omessi" in r["stdout"]


def test_truncate_middle_keeps_head_and_tail() -> None:
    text = "a" * 10 + "b" * 10 + "c" * 10
    out, cut = truncate_middle(text, 10)
    assert cut and out.startswith("aaaaa") and out.endswith("ccccc") and "20 caratteri omessi" in out
    assert truncate_middle("corto", 10) == ("corto", False)


# --------------------------------------------------------------------------- file


async def test_fs_write_read_append(server, workspace: Path) -> None:
    async with Client(server) as client:
        w = await call(client, "fs_write", {"path": "cartella/nota.txt", "content": "prima riga\n"})
        assert w["bytes_written"] == len("prima riga\n")
        await call(client, "fs_write", {"path": "cartella/nota.txt", "content": "più dati\n", "append": True})
        r = await call(client, "fs_read", {"path": "cartella/nota.txt"})
        assert r["content"] == "prima riga\npiù dati\n"
        assert r["eof"] is True
        assert Path(r["path"]) == workspace / "cartella" / "nota.txt"


async def test_fs_read_does_not_split_multibyte_characters(server) -> None:
    async with Client(server) as client:
        await call(client, "fs_write", {"path": "u.txt", "content": "àèì"})
        r = await call(client, "fs_read", {"path": "u.txt", "limit": 3})
        assert r["content"] == "à"
        assert r["bytes_read"] == 2 and r["eof"] is False
        r = await call(client, "fs_read", {"path": "u.txt", "offset": 2})
        assert r["content"] == "èì" and r["eof"] is True


async def test_fs_binary_round_trip_and_text_refusal(server) -> None:
    async with Client(server) as client:
        blob = bytes(range(256))
        await call(client, "fs_write", {"path": "b.bin", "content": base64.b64encode(blob).decode(), "encoding": "base64"})
        r = await call(client, "fs_read", {"path": "b.bin", "encoding": "base64"})
        assert base64.b64decode(r["content"]) == blob
        assert "base64" in await call_error(client, "fs_read", {"path": "b.bin"})


async def test_fs_list_move_delete(server, workspace: Path) -> None:
    async with Client(server) as client:
        for name in ["a.txt", "b.log", "dir/c.txt"]:
            await call(client, "fs_write", {"path": name, "content": "x"})
        flat = await call(client, "fs_list", {"path": "."})
        assert {Path(e["path"]).name for e in flat["entries"]} == {"a.txt", "b.log", "dir"}
        deep = await call(client, "fs_list", {"path": ".", "pattern": "*.txt", "recursive": True})
        assert {Path(e["path"]).name for e in deep["entries"]} == {"a.txt", "c.txt"}
        limited = await call(client, "fs_list", {"path": ".", "max_entries": 1})
        assert len(limited["entries"]) == 1 and limited["truncated"] is True

        assert "overwrite" in await call_error(client, "fs_move", {"source": "a.txt", "destination": "b.log"})
        await call(client, "fs_move", {"source": "a.txt", "destination": "b.log", "overwrite": True})
        assert not (workspace / "a.txt").exists() and (workspace / "b.log").read_text() == "x"

        assert "recursive" in await call_error(client, "fs_delete", {"path": "dir"})
        await call(client, "fs_delete", {"path": "dir", "recursive": True})
        await call(client, "fs_delete", {"path": "b.log"})
        assert sorted(p.name for p in workspace.iterdir()) == []


# --------------------------------------------------------------------------- processi


async def test_proc_list_and_kill(server) -> None:
    async with Client(server) as client:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        try:
            listed = await call(client, "proc_list", {"name_contains": "python"})
            assert proc.pid in {p["pid"] for p in listed["processes"]}
            killed = await call(client, "proc_kill", {"pid": proc.pid})
            assert proc.pid in killed["killed"]
            assert proc.wait(timeout=10) is not None
        finally:
            if proc.poll() is None:
                proc.kill()


async def test_proc_kill_refuses_runtime_itself(server) -> None:
    async with Client(server) as client:
        assert "se stesso" in await call_error(client, "proc_kill", {"pid": os.getpid()})


@pytest.mark.skipif(not WINDOWS, reason="semantica dei codici di uscita di PowerShell")
async def test_powershell_exit_codes(server) -> None:
    async with Client(server) as client:
        ok = await call(client, "exec_run", {"command": "Get-Location | Out-Null"})
        failed = await call(client, "exec_run", {"command": "Get-Item 'C:\\non\\esiste\\davvero'"})
        explicit = await call(client, "exec_run", {"command": "exit 7"})
    assert ok["exit_code"] == 0
    assert failed["exit_code"] == 1
    assert explicit["exit_code"] == 7
