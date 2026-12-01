from __future__ import annotations

import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parents[1]
EXAMPLE_ACTION = REPO / "examples" / "actions" / "text_word_count"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def runtime_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Avvia un vero processo runtime su HTTP e ne restituisce l'URL MCP."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "bridge_runtime", "--transport", "http", "--port", str(port), "--workspace", str(tmp_path_factory.mktemp("ws")), "--store", str(tmp_path_factory.mktemp("store"))],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        deadline = time.monotonic() + 30
        while True:
            if proc.poll() is not None:
                out = proc.stdout.read().decode(errors="replace") if proc.stdout else ""
                raise RuntimeError(f"il runtime e' terminato all'avvio (codice {proc.returncode}):\n{out}")
            try:
                httpx.get(f"http://127.0.0.1:{port}/", timeout=1)
                break
            except httpx.TransportError:
                if time.monotonic() > deadline:
                    raise TimeoutError("il runtime non ha aperto la porta entro 30 s")
                time.sleep(0.2)
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
