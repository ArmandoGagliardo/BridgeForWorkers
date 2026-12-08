"""Collegamento remoto: MCP sopra una connessione WebSocket aperta dal runtime verso il server.

Il runtime e' il server MCP, ma e' lui ad aprire la connessione: cosi' una macchina dietro NAT o
firewall si collega senza aprire porte. Ogni messaggio WebSocket di testo e' un messaggio JSON-RPC.
"""

from __future__ import annotations

import logging
import random
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
from mcp import types
from mcp.shared.message import SessionMessage

log = logging.getLogger("bridge.remote")

MACHINE_HEADER = "X-Bridge-Machine"
#: Codice di chiusura WebSocket con cui il server rifiuta un token o un nome: il runtime non riprova.
REJECTED = 4401


@asynccontextmanager
async def message_streams(
    receive_text: Callable[[], Awaitable[str]], send_text: Callable[[str], Awaitable[Any]]
) -> AsyncIterator[tuple[Any, Any]]:
    """Trasforma un canale di testo (un messaggio per JSON-RPC) negli stream di SessionMessage usati da MCP.

    Quando il canale si chiude, lo stream di lettura termina e la sessione MCP si chiude con lui.
    """
    read_writer, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write_stream, write_reader = anyio.create_memory_object_stream[SessionMessage](0)

    async def reader() -> None:
        async with read_writer:
            while True:
                try:
                    text = await receive_text()
                except Exception:  # connessione chiusa o caduta
                    return
                try:
                    message = types.jsonrpc_message_adapter.validate_json(text, by_name=False)
                except Exception as exc:
                    await read_writer.send(exc)
                    continue
                await read_writer.send(SessionMessage(message))

    async def writer() -> None:
        broken = False
        async with write_reader:
            async for session_message in write_reader:
                if broken:
                    continue  # connessione chiusa: si scarta, cosi' chi scrive non resta bloccato
                try:
                    await send_text(session_message.message.model_dump_json(by_alias=True, exclude_unset=True))
                except Exception:
                    broken = True

    async with anyio.create_task_group() as tg:
        tg.start_soon(reader)
        tg.start_soon(writer)
        try:
            yield read_stream, write_stream
        finally:
            tg.cancel_scope.cancel()


async def serve_once(server: Any, url: str, token: str, name: str) -> None:
    """Una connessione: apre il WebSocket verso il server e serve MCP finche' resta aperto."""
    from websockets.asyncio.client import connect

    headers = {"Authorization": f"Bearer {token}", MACHINE_HEADER: name}
    async with connect(url, additional_headers=headers, max_size=None, ping_interval=20, ping_timeout=60) as ws:
        log.info("collegato a %s come '%s'", url, name)
        async with message_streams(ws.recv, ws.send) as (read, write):
            await server.run(read, write, server.create_initialization_options())


async def serve_forever(server: Any, url: str, token: str, name: str | None = None, *, max_backoff: float = 30.0) -> None:
    """Resta collegato al server, riconnettendosi con attesa crescente se la connessione cade.

    Si ferma solo se il server rifiuta token o nome (codice 4401): riprovare non servirebbe.
    """
    from websockets.exceptions import ConnectionClosed, InvalidStatus

    name = name or socket.gethostname()
    backoff = 1.0
    while True:
        try:
            await serve_once(server, url, token, name)
            backoff = 1.0
        except InvalidStatus as e:
            if e.response.status_code in (401, 403, 409):
                raise RuntimeError(f"il server ha rifiutato il collegamento ({e.response.status_code}): controlla token e nome") from None
            log.warning("collegamento rifiutato (%s), riprovo", e.response.status_code)
        except ConnectionClosed as e:
            if e.rcvd is not None and e.rcvd.code == REJECTED:
                raise RuntimeError(f"il server ha rifiutato il collegamento: {e.rcvd.reason}") from None
            log.warning("connessione chiusa (%s), riprovo", e)
        except OSError as e:
            log.warning("server non raggiungibile (%s), riprovo tra %.0f s", e, backoff)
        await anyio.sleep(backoff * (0.5 + random.random() / 2))
        backoff = min(backoff * 2, max_backoff)
