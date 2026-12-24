"""External runners: Settings > Runners (admins), a project's runner (its owner), and the socket an
external runner connects to (``/api/runners/connect``, its token in the Authorization header)."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request, WebSocket
from plainboard_protocol.tunnel import CLOSE_REFUSED

from ..db import sessionmaker
from ..events import bus
from ..schemas import ProjectRunnerIn, ProjectRunnerOut, RunnerChoice, RunnerCreated, RunnerIn, RunnerOut, UnpushedOut
from ..services import permissions
from ..services import projects as project_service
from ..services import runners as runner_service
from . import tunnels
from .deps import Runs, Session, Who
from .guard import is_https

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["runners"])
sockets = APIRouter()


def url_of(request: Request) -> str:
    """PlainBoard's address as the browser reached it: where the runner connects to."""
    host = request.headers.get("x-forwarded-host", "").split(",")[0].strip() or request.headers.get("host", "localhost")
    return f"{'https' if is_https(request) else 'http'}://{host}"


@router.get("/runners", response_model=list[RunnerOut])
async def list_runners(session: Session, runs: Runs) -> list[RunnerOut]:
    return await runner_service.listing(session, runs.runners)


@router.get("/runners/choices", response_model=list[RunnerChoice])
async def new_project_runners(session: Session, runs: Runs, who: Who) -> list[RunnerChoice]:
    """Where a new project of the user may start (the project wizard asks when there is more than one)."""
    return await runner_service.for_new_project(session, runs.runners, who.user)


@router.post("/runners", response_model=RunnerCreated)
async def create_runner(body: RunnerIn, request: Request, session: Session, runs: Runs) -> RunnerCreated:
    runner, token = await runner_service.create(session, body.name)
    return await runner_service.created(session, runs.runners, runner, token, url_of(request))


@router.patch("/runners/{runner_id}", response_model=RunnerOut)
async def rename_runner(runner_id: int, body: RunnerIn, session: Session, runs: Runs) -> RunnerOut:
    await runner_service.rename(session, await runner_service.get(session, runner_id), body.name)
    return next(r for r in await runner_service.listing(session, runs.runners) if r.id == runner_id)


@router.post("/runners/{runner_id}/token", response_model=RunnerCreated)
async def new_runner_token(runner_id: int, request: Request, session: Session, runs: Runs) -> RunnerCreated:
    """The old token stops working, and its connection ends."""
    runner = await runner_service.get(session, runner_id)
    token = await runner_service.new_secret(session, runner)
    runs.runners.forget(runner_id)
    return await runner_service.created(session, runs.runners, runner, token, url_of(request))


@router.delete("/runners/{runner_id}", status_code=204)
async def delete_runner(runner_id: int, session: Session, runs: Runs) -> None:
    await runner_service.remove(session, await runner_service.get(session, runner_id))
    runs.runners.forget(runner_id)


@router.get("/projects/{project_id}/runner", response_model=ProjectRunnerOut)
async def project_runner(project_id: int, session: Session, runs: Runs) -> ProjectRunnerOut:
    return await runner_service.choices(session, runs.runners, await project_service.get(session, project_id))


@router.get("/projects/{project_id}/runner/unpushed", response_model=UnpushedOut)
async def project_unpushed(project_id: int, session: Session, runs: Runs) -> UnpushedOut:
    """Asked before a move: what of the agents' work on the current runner is on no remote."""
    return await runner_service.unpushed(session, runs.runners, await project_service.get(session, project_id))


@router.put("/projects/{project_id}/runner", response_model=ProjectRunnerOut)
async def set_project_runner(project_id: int, body: ProjectRunnerIn, session: Session, runs: Runs) -> ProjectRunnerOut:
    project = await project_service.get(session, project_id)
    await permissions.check_runner(session, project, body.runner_id)
    project = await runner_service.assign(session, runs.runners, project, body.runner_id)
    bus.publish(project.id, "project.updated", project_service.to_out(project))
    runs.wake()
    return await runner_service.choices(session, runs.runners, project)


@sockets.websocket("/api/runners/connect")
async def connect(websocket: WebSocket) -> None:
    """The tunnel of an external runner (orchestration/tunnel.py)."""
    token = tunnels.token_of(websocket)
    async with sessionmaker()() as session:
        runner = await runner_service.authenticate(session, token) if token else None
    if runner is None:
        log.info("A runner was refused: unknown or revoked token")
        await websocket.close(code=CLOSE_REFUSED)
        return
    runs = websocket.app.state.runs
    await tunnels.serve(websocket, runner.id, "Runner", "", runs.runner_connected, runs.runner_gone)
