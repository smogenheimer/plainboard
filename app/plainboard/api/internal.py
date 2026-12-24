"""Internal API for the runner: tool calls and file uploads, authenticated by per-run tokens."""

from __future__ import annotations

import asyncio
import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from plainboard_protocol import TOOL_PENDING_HEADER, ToolCallResult
from plainboard_protocol.builds import AgentBuildEnd, AgentBuildIn, AgentBuildOut

from ..models import Agent
from ..orchestration.runner_client import RunnerError
from ..services import agents as agent_service
from ..services import board as board_service
from ..services import docs as docs_service
from ..services import skills as skill_service
from ..services.errors import ServiceError
from .deps import Runs, Session

router = APIRouter(prefix="/api/internal", tags=["internal"], include_in_schema=False)


def _context(runs: Runs, run_id: int, authorization: str | None):
    token = (authorization or "").removeprefix("Bearer ").strip()
    ctx = runs.context_for_token(token, run_id) if token else None
    if ctx is None:
        raise HTTPException(401, "Invalid or expired run token")
    return ctx


def _writer(ctx):
    """A turn that may change something: a question (``RunContext.tools``) only reads."""
    if ctx.tools is not None:
        raise HTTPException(403, "This turn only reads")
    return ctx


# A tool call that takes longer is answered "pending" and asked for again: a proxy between an external runner
# and the app (Cloudflare: 100 s) ends a longer request, and the tool's result would reach nobody.
TOOL_ANSWER_SECONDS = 60.0
KEEP_UNASKED_SECONDS = 900  # a result its turn never asked for again
_calls: dict[str, tuple[int, asyncio.Task[ToolCallResult]]] = {}  # call id -> (run, the call at work)


async def _answer(call_id: str) -> ToolCallResult:
    task = _calls[call_id][1]
    await asyncio.wait({task}, timeout=TOOL_ANSWER_SECONDS)
    if not task.done():
        return ToolCallResult(text="", pending=call_id)
    del _calls[call_id]
    return task.result()


def _drop(call_id: str, task: asyncio.Task) -> None:
    if call_id in _calls and _calls[call_id][1] is task:
        del _calls[call_id]


@router.post("/runs/{run_id}/tools/{name}", response_model=ToolCallResult)
async def call_tool(run_id: int, name: str, args: dict[str, Any], runs: Runs, request: Request, authorization: str | None = Header(default=None)) -> ToolCallResult:
    ctx = _context(runs, run_id, authorization)
    if not request.headers.get(TOOL_PENDING_HEADER):  # a runner older than that: it waits for the whole call
        return await runs.execute_tool(ctx, name, args)
    call_id = secrets.token_hex(8)
    task = asyncio.create_task(runs.execute_tool(ctx, name, args), name=f"tool-{name}-{run_id}")
    task.add_done_callback(lambda t: asyncio.get_running_loop().call_later(KEEP_UNASKED_SECONDS, _drop, call_id, t))
    _calls[call_id] = (run_id, task)
    return await _answer(call_id)


@router.post("/runs/{run_id}/tools/pending/{call_id}", response_model=ToolCallResult)
async def pending_tool_call(run_id: int, call_id: str, runs: Runs, authorization: str | None = Header(default=None)) -> ToolCallResult:
    _context(runs, run_id, authorization)
    if _calls.get(call_id, (None,))[0] != run_id:
        return ToolCallResult(text="This tool call's result is gone.", is_error=True)
    return await _answer(call_id)


@router.get("/runs/{run_id}/skills/{skill_id}")
async def skill_archive(run_id: int, skill_id: int, runs: Runs, session: Session, authorization: str | None = Header(default=None)) -> Response:
    """The zip of one of the turn's skills: the runner fetches it when what it laid down is older."""
    ctx = _context(runs, run_id, authorization)
    try:
        data = await skill_service.archive_for_agent(session, ctx.project_id, ctx.agent_id, skill_id)
    except ServiceError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return Response(data, media_type="application/zip")


@router.post("/runs/{run_id}/attachments", response_model=ToolCallResult)
async def upload_attachment(
    run_id: int,
    runs: Runs,
    session: Session,
    file: UploadFile,
    task_number: int = Form(...),
    replaces: int | None = Form(default=None),
    authorization: str | None = Header(default=None),
) -> ToolCallResult:
    ctx = _writer(_context(runs, run_id, authorization))
    try:
        task = await board_service.get_task_by_number(session, ctx.project_id, task_number)
        attachment = await board_service.add_attachment(
            session, task, file.filename or "file", file.content_type or "", file.file, agent_id=ctx.agent_id, replaces=replaces
        )
    except ServiceError as exc:
        return ToolCallResult(text=str(exc), is_error=True)
    earlier = f", replaces {attachment.replaces_id}" if attachment.replaces_id else ""
    return ToolCallResult(text=f"Attached {attachment.filename} to ticket #{task.number} (attachment id {attachment.id}{earlier}).")


@router.post("/runs/{run_id}/doc-files", response_model=ToolCallResult)
async def upload_doc_file(
    run_id: int,
    runs: Runs,
    session: Session,
    file: UploadFile,
    site: str = Form(...),
    authorization: str | None = Header(default=None),
) -> ToolCallResult:
    """The attach_doc_file tool: a file of a doc site, kept for good (services/docs.py)."""
    ctx = _writer(_context(runs, run_id, authorization))
    try:
        found = await docs_service.find_site(session, ctx.project_id, site)
        writer = await agent_service.get(session, ctx.agent_id)
        if writer.doc_site_id != found.id:
            return ToolCallResult(text=f"Only the doc agent of {found.slug} adds its files.", is_error=True)
        attachment = await docs_service.add_file(session, found, file.filename or "file", file.content_type or "", file.file, agent_id=ctx.agent_id)
    except ServiceError as exc:
        return ToolCallResult(text=str(exc), is_error=True)
    return ToolCallResult(text=f"Added {attachment.filename} to doc site {found.slug} (file {attachment.id}). In a page: {docs_service.file_markdown(attachment)}")


@router.post("/runs/{run_id}/chat-files", response_model=ToolCallResult)
async def send_chat_files(
    run_id: int,
    runs: Runs,
    session: Session,
    files: list[UploadFile] = File(default=[]),
    attachment_ids: str = Form(default=""),
    authorization: str | None = Header(default=None),
) -> ToolCallResult:
    """The send_files tool: existing attachments and new files from the agent's workspace, into its chat."""
    ctx = _writer(_context(runs, run_id, authorization))
    try:
        ids = [int(i) for i in attachment_ids.split(",") if i.strip()]
        shown = await board_service.project_attachments(session, ctx.project_id, ids)
        for file in files:
            shown.append(
                await board_service.store_attachment(session, ctx.project_id, file.filename or "file", file.content_type or "", file.file, agent_id=ctx.agent_id)
            )
        if not shown:
            return ToolCallResult(text="Nothing to send: give paths or attachment_ids.", is_error=True)
        await agent_service.send_files(session, await agent_service.get(session, ctx.agent_id), shown, run_id=ctx.run_id)
    except (ServiceError, ValueError) as exc:
        return ToolCallResult(text=str(exc), is_error=True)
    return ToolCallResult(text=f"Shown in your chat: {', '.join(f'{a.filename} (attachment {a.id})' for a in shown)}.")


# --- an agent's own builds: its command pb-build asks (orchestration/agent_builds.py), with a token of its turn or job


async def _builder(runs: Runs, session: Session, authorization: str | None = Header(default=None)) -> tuple[str, Agent]:
    who = await runs.builds.agents.who(session, (authorization or "").removeprefix("Bearer ").strip())
    if who is None:
        raise HTTPException(401, "This turn or job is over")
    return who


Builder = Annotated[tuple[str, Agent], Depends(_builder)]


def _again(exc: RunnerError) -> HTTPException:
    return HTTPException(503, str(exc)[:300])  # the command asks again


@router.post("/builds", response_model=AgentBuildOut)
async def start_agent_build(body: AgentBuildIn, who: Builder, runs: Runs, session: Session) -> AgentBuildOut:
    """404: it runs right there, without the queue."""
    try:
        return await runs.builds.agents.submit(session, *who, body)
    except RunnerError as exc:
        raise _again(exc) from exc


@router.get("/builds/{key}", response_model=AgentBuildOut)
async def agent_build(key: str, who: Builder, runs: Runs, session: Session) -> AgentBuildOut:
    return await runs.builds.agents.state(session, who[0], key)


@router.get("/builds/{key}/results")
async def agent_build_results(key: str, who: Builder, runs: Runs, session: Session, log: int, offset: int = Query(0, ge=0)) -> StreamingResponse:
    try:
        size, pieces = await runs.builds.agents.results(session, who[0], key, log, offset)
    except RunnerError as exc:
        raise _again(exc) from exc
    return StreamingResponse(pieces, media_type="application/gzip", headers={"X-Size": str(size)})


@router.post("/builds/{key}/end", status_code=204)
async def end_agent_build(key: str, body: AgentBuildEnd, who: Builder, runs: Runs, session: Session) -> None:
    await runs.builds.agents.end(session, who[0], key, body)


@router.delete("/builds/{key}", status_code=204)
async def cancel_agent_build(key: str, who: Builder, runs: Runs, session: Session) -> None:
    await runs.builds.agents.cancel(session, who[0], key)
