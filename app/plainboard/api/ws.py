from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..events import INSTALLATION, bus, personal
from ..services.access import Need
from .deps import socket_role, who_is

router = APIRouter()


@router.websocket("/api/projects/{project_id}/ws")
async def project_events(websocket: WebSocket, project_id: int) -> None:
    if not await socket_role(websocket, project_id, Need.VIEWER):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    queue = bus.subscribe(project_id)
    who = await who_is(websocket)
    further = INSTALLATION if who is None or who.user is None or who.is_admin else personal(who.user.id)
    if who is not None:
        bus.join(further, queue)

    async def pump() -> None:
        while True:
            await websocket.send_json(await queue.get())

    sender = asyncio.create_task(pump())
    try:
        while True:  # keep the socket open; client may send pings
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        sender.cancel()
        bus.unsubscribe(project_id, queue)
        bus.unsubscribe(further, queue)
