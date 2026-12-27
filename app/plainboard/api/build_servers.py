"""Build servers (#299): Settings > Build servers (everyone's own, for admins all), a project's switch and its builds, and the socket a
build server connects to (``/api/build-servers/connect``, its token in the Authorization header)."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Query, Request, WebSocket
from plainboard_protocol.builds import BUILDER_ROLE
from plainboard_protocol.tunnel import CLOSE_REFUSED

from ..db import sessionmaker
from ..schemas import BuildOut, BuildServerCreated, BuildServerIn, BuildServerOut, BuildServerUpdate, BuildSettingsIn, BuildSettingsOut
from ..services import builds as build_service
from ..services import projects as project_service
from . import tunnels
from .deps import Runs, Session, Who
from .runners import url_of

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["build servers"])
sockets = APIRouter()


@router.get("/build-servers", response_model=list[BuildServerOut])
async def list_build_servers(session: Session, runs: Runs, who: Who) -> list[BuildServerOut]:
    return await build_service.listing(session, runs.builds.servers, who.user)


@router.post("/build-servers", response_model=BuildServerCreated)
async def create_build_server(body: BuildServerIn, request: Request, session: Session, runs: Runs, who: Who) -> BuildServerCreated:
    server, token = await build_service.create(session, body, who.user)
    runs.builds.changed(server.owner_id)
    return await build_service.created(session, runs.builds.servers, server, token, url_of(request), who.user)


@router.patch("/build-servers/{server_id}", response_model=BuildServerOut)
async def change_build_server(server_id: int, body: BuildServerUpdate, session: Session, runs: Runs, who: Who) -> BuildServerOut:
    server = await build_service.change(session, await build_service.managed(session, server_id, who.user), body)
    if body.limits is not None:
        await runs.builds.send_limits(server)
    runs.builds.changed(server.owner_id)
    return await build_service.out(session, runs.builds.servers, server_id, who.user)


@router.post("/build-servers/{server_id}/token", response_model=BuildServerCreated)
async def new_build_server_token(server_id: int, request: Request, session: Session, runs: Runs, who: Who) -> BuildServerCreated:
    """The old token stops working, and its connection ends."""
    server = await build_service.managed(session, server_id, who.user)
    token = await build_service.new_secret(session, server)
    runs.builds.servers.forget(server_id)
    runs.builds.changed(server.owner_id)
    return await build_service.created(session, runs.builds.servers, server, token, url_of(request), who.user)


@router.delete("/build-servers/{server_id}", status_code=204)
async def delete_build_server(server_id: int, session: Session, runs: Runs, who: Who) -> None:
    server = await build_service.managed(session, server_id, who.user)
    await runs.builds.server_goes(server_id)
    await build_service.remove(session, server)
    runs.builds.servers.forget(server_id)
    runs.builds.changed(server.owner_id)


@router.get("/projects/{project_id}/builds/settings", response_model=BuildSettingsOut)
async def project_build_settings(project_id: int, session: Session, runs: Runs) -> BuildSettingsOut:
    return await build_service.settings_out(session, runs.builds.servers, await project_service.get(session, project_id))


@router.put("/projects/{project_id}/builds/settings", response_model=BuildSettingsOut)
async def set_project_build_settings(project_id: int, body: BuildSettingsIn, session: Session, runs: Runs, who: Who) -> BuildSettingsOut:
    project = await project_service.get(session, project_id)
    await build_service.save_settings(session, project, body, who.user)
    runs.builds.changed()
    return await build_service.settings_out(session, runs.builds.servers, project)


@router.get("/projects/{project_id}/builds", response_model=list[BuildOut])
async def project_builds(
    project_id: int, session: Session, offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=200)] = 50
) -> list[BuildOut]:
    return await build_service.list_out(session, project_id, offset, limit)


@router.post("/projects/{project_id}/builds/{build_id}/cancel", response_model=BuildOut)
async def cancel_build(project_id: int, build_id: int, session: Session, runs: Runs, who: Who) -> BuildOut:
    build = await build_service.get_build(session, project_id, build_id)
    await runs.builds.cancel(session, build, by=who.name or "a person")
    return await build_service.one_out(session, build)


@sockets.websocket("/api/build-servers/connect")
async def connect(websocket: WebSocket) -> None:
    """The tunnel of a build server (orchestration/build_servers.py)."""
    token = tunnels.token_of(websocket)
    async with sessionmaker()() as session:
        server = await build_service.authenticate(session, token) if token else None
    if server is None:
        log.info("A build server was refused: unknown or revoked token")
        await websocket.close(code=CLOSE_REFUSED)
        return
    builds = websocket.app.state.runs.builds
    await tunnels.serve(websocket, server.id, "Build server", BUILDER_ROLE, builds.connected, builds.gone)
