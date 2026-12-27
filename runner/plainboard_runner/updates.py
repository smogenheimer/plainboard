"""The routes of a self-update (selfupdate.py): an external runner has them, and a builder."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import selfupdate

router = APIRouter()


@router.post("/update")
async def stage_update(request: Request) -> dict[str, bool]:
    """An external runner's self-update (selfupdate.py): the app's code, checked and unpacked; started with /update/restart.
    409: this runner can't take it (a new image is needed); 400: it did not arrive whole."""
    data = await request.body()
    try:
        await asyncio.to_thread(selfupdate.stage, data, request.headers.get("x-plainboard-sha256", ""), request.headers.get("x-plainboard-commit", ""))
    except selfupdate.Refused as exc:
        raise HTTPException(409, str(exc)) from exc
    except selfupdate.Broken as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"staged": True}


class UpdateRestart(BaseModel):
    commit: str


@router.post("/update/restart")
async def restart_for_update(body: UpdateRestart) -> dict[str, bool]:
    try:
        selfupdate.restart(body.commit)
    except selfupdate.Broken as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"restarting": True}
