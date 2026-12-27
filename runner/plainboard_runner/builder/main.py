"""The builder's HTTP service, reached only through its own connection to PlainBoard. Started in the
runner's image by deploy/build-server-compose.yml, as root: it needs Docker's socket."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
from plainboard_protocol.builds import AGENT_FEATURE, BUILDER_ROLE, SHA, BuilderLimits, BuilderStatus, BuildHeads, BuildHeadsSpec, BuildsKnown, BuildSpec, BuildState
from plainboard_protocol.tunnel import FLOW_FEATURE

from .. import connect, updates
from . import config
from .docker import Docker, DockerError
from .engine import Engine, Missing
from .space import NoRoom
from .store import BadPack, PackTooLarge

log = logging.getLogger("plainboard.builder")

MAX_READ = 4 * 1024 * 1024


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not connect.APP_URL or not config.TOKEN:
        raise RuntimeError("PLAINBOARD_URL and PLAINBOARD_BUILDER_TOKEN are needed")
    engine = app.state.engine = Engine(Docker())
    engine.begin()
    line = asyncio.create_task(connect.serve(connect.APP_URL, config.TOKEN, path=config.CONNECT_PATH, role=BUILDER_ROLE, features=[FLOW_FEATURE, AGENT_FEATURE]))
    try:
        yield
    finally:
        line.cancel()
        await asyncio.gather(line, return_exceptions=True)
        await engine.close()


def _engine(request: Request) -> Engine:
    return request.app.state.engine


router = APIRouter()
Own = Depends(_engine)


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.put("/limits", status_code=204)
async def set_limits(body: BuilderLimits, engine: Engine = Own) -> None:
    engine.set_limits(body)


@router.get("/status", response_model=BuilderStatus)
async def status(engine: Engine = Own) -> BuilderStatus:
    return engine.status()


@router.post("/builds/heads", response_model=BuildHeads)
async def heads(body: BuildHeadsSpec, engine: Engine = Own) -> BuildHeads:
    return await engine.heads(body.project, body.repository, body.commits, body.submodule)


@router.put("/builds/{build_id}/source", status_code=204)
async def source(
    request: Request, build_id: str, project: int = Query(ge=0), repository: int = Query(ge=0), commit: str = Query(pattern=SHA), submodule: str = Query("", max_length=1000), engine: Engine = Own
) -> None:
    """The code as a git pack, taken in as it comes. 422: not whole; 507: no room for it."""
    try:
        await engine.receive(project, repository, commit, request.stream(), submodule)
    except BadPack as exc:
        raise HTTPException(422, str(exc)[:1000]) from exc
    except (NoRoom, PackTooLarge) as exc:
        raise HTTPException(507, str(exc)[:1000]) from exc


@router.post("/builds/{build_id}/start", response_model=BuildState)
async def start(build_id: str, body: BuildSpec, engine: Engine = Own) -> BuildState:
    """409: its code is not here (any more): send it, then start it again."""
    if body.id != build_id:
        raise HTTPException(422, "Two different ids")
    if len({s.repository for s in body.sources}) < len(body.sources) or len({s.folder for s in body.sources}) < len(body.sources):
        raise HTTPException(422, "A repository or folder is named twice")
    if body.cwd not in {s.folder for s in body.sources}:
        raise HTTPException(422, "cwd is not the folder of a source")
    try:
        return await engine.start(body)
    except Missing as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/builds", response_model=BuildsKnown)
async def builds(engine: Engine = Own) -> BuildsKnown:
    return engine.known()


def _known(build_id: str, engine: Engine) -> None:
    if build_id not in engine.builds:
        raise HTTPException(404, "Unknown build")


@router.get("/builds/{build_id}/output")
async def build_output(build_id: str, offset: int = Query(0, ge=0), limit: int = Query(1024 * 1024, ge=1), engine: Engine = Own) -> Response:
    _known(build_id, engine)
    return Response(await asyncio.to_thread(engine.read_output, build_id, offset, min(limit, MAX_READ)), media_type="application/octet-stream")


@router.get("/builds/{build_id}/results")
async def build_results(build_id: str, offset: int = Query(0, ge=0), limit: int = Query(1024 * 1024, ge=1), engine: Engine = Own) -> Response:
    """The result files as a .tar.gz (BuildState.results_bytes), once the build ended."""
    _known(build_id, engine)
    return Response(await asyncio.to_thread(engine.read_results, build_id, offset, min(limit, MAX_READ)), media_type="application/octet-stream")


@router.post("/builds/{build_id}/stop")
async def stop(build_id: str, engine: Engine = Own) -> dict[str, bool]:
    _known(build_id, engine)
    return {"stopped": engine.stop(build_id)}


@router.delete("/builds/{build_id}", status_code=204)
async def forget(build_id: str, engine: Engine = Own) -> None:
    await engine.forget(build_id)


@router.delete("/projects/{project}", status_code=204)
async def forget_project(project: int, engine: Engine = Own) -> None:
    try:
        await engine.forget_project(project)
    except DockerError as exc:
        raise HTTPException(503, str(exc)) from exc


app = FastAPI(title="PlainBoard Builder", lifespan=lifespan, openapi_url=None)
app.include_router(router)
app.include_router(updates.router)
