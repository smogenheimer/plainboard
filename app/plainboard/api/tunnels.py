"""The socket of a machine that connected out to PlainBoard: an external runner (``/api/runners/connect``) or a
build server (``/api/build-servers/connect``). Both speak the same tunnel (plainboard_protocol/tunnel.py)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import struct
from collections.abc import Awaitable, Callable

import anyio
from fastapi import WebSocket
from plainboard_protocol.tunnel import CLOSE_PROTOCOL, CLOSE_REFUSED, DEAD_SECONDS, PING_SECONDS, PROTOCOL
from starlette.websockets import WebSocketDisconnect

from ..orchestration.tunnel import Tunnel, TunnelClosed

log = logging.getLogger(__name__)


def token_of(websocket: WebSocket) -> str:
    return websocket.headers.get("authorization", "").removeprefix("Bearer ").strip()


async def serve(
    websocket: WebSocket, machine_id: int, what: str, role: str,
    connected: Callable[[int, Tunnel, dict], Awaitable[None]], gone: Callable[[int, Tunnel], Awaitable[None]],
) -> None:  # fmt: skip
    """It says hello first, then answers what the app sends. Both sides ping every ``PING_SECONDS``; a line
    silent for ``DEAD_SECONDS`` is gone (half-open). A newer connection with the same token replaces this one
    (``CLOSE_REPLACED``). ``role``: what its hello must say it is (a runner says nothing)."""
    await websocket.accept()

    async def send(frame: str | bytes) -> None:
        if isinstance(frame, str):
            await websocket.send_text(frame)
        else:
            await websocket.send_bytes(frame)

    tunnel = Tunnel(send, machine_id)
    try:
        hello = json.loads(await asyncio.wait_for(websocket.receive_text(), 30))
        if not isinstance(hello, dict) or hello.get("t") != "hello":
            raise ValueError("no hello")
    except (TimeoutError, ValueError, WebSocketDisconnect, RuntimeError, KeyError):
        with contextlib.suppress(RuntimeError):
            await websocket.close(code=4400)
        return
    if str(hello.get("role") or "") != role:
        log.warning("%s %s says it is %r: refused", what, machine_id, hello.get("role"))
        with contextlib.suppress(RuntimeError):
            await websocket.close(code=CLOSE_REFUSED)
        return
    if hello.get("protocol") != PROTOCOL:
        log.warning("%s %s speaks tunnel protocol %s, PlainBoard %s: it has to be updated", what, machine_id, hello.get("protocol"), PROTOCOL)
        with contextlib.suppress(RuntimeError):
            await websocket.close(code=CLOSE_PROTOCOL)
        return
    features = hello.get("features")
    tunnel.flow = isinstance(features, list) and "flow" in features

    async def ping() -> None:
        while True:
            await asyncio.sleep(PING_SECONDS)
            await tunnel.send_json({"t": "ping"})

    pinger = asyncio.create_task(ping())
    ended = asyncio.create_task(tunnel.ended.wait())
    receiving: asyncio.Task | None = None
    reason = "closed"
    try:
        await connected(machine_id, tunnel, hello)  # in here: whatever ends it, the connection is let go
        while True:
            receiving = receiving or asyncio.create_task(websocket.receive())
            done, _ = await asyncio.wait({receiving, ended, pinger}, timeout=DEAD_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            if ended in done:
                reason = f"ended here ({tunnel.close_code})"
                break
            if pinger in done:
                reason = "the ping could not be sent"
                break
            if not done:
                reason = f"nothing heard for {DEAD_SECONDS} s"
                break
            message = receiving.result()
            receiving = None
            if message["type"] == "websocket.disconnect":
                reason = "it left"
                break
            tunnel.feed(message["text"] if message.get("text") is not None else message["bytes"])
    except (WebSocketDisconnect, RuntimeError, ValueError, TunnelClosed, TypeError, AttributeError, KeyError, struct.error) as exc:  # the last ones: it sent nonsense
        reason = type(exc).__name__
    finally:
        log.info("%s %s: connection ended: %s", what, machine_id, reason)
        for task in (pinger, ended, receiving):
            if task is not None:
                task.cancel()
        code = tunnel.close_code
        tunnel.close()
        # Also when the handler is cancelled (the app stops, a test leaves the socket): cut off in its commit, the
        # database connection stayed in a transaction and held SQLite's write lock (seen: a test hung for 2 min).
        with anyio.CancelScope(shield=True):
            await gone(machine_id, tunnel)
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
            await websocket.close(code=code)
