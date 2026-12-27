"""Support agents (#253, services/support.py, orchestration/support.py).

From outside, with a support agent's key (``Authorization: Bearer pbsa_...``), asynchronous:
- ``POST /api/v1/support/requests`` ``{question, conversation?, wait?}``: 202 with the request (``SupportRequestOut``);
  ``wait`` (0-60 s) holds the answer back that long at most. The same ``conversation`` goes on in the same session.
- ``POST /api/v1/support/messages`` ``{conversation, messages: [{id, author, at, text}], answer?, wait?}`` (#256): a
  chat's messages, up to 100 at once. ``answer: false`` only reads them along (no turn); otherwise those close together
  make one turn (``request``, whose ``reply_to`` names the message answered). 202 ``SupportMessagesOut``.
- Both also as multipart with files (#318, services/support_files.py): ``requests`` with the same names as form fields
  and files ``file`` (the question may be empty); ``messages`` with the JSON in the field ``payload`` and files
  ``files[<n>]``, n being the message's position in ``messages`` from 0 (its text may be empty). The answer then also has
  ``files`` and ``files_refused`` ``[{message, message_id, file, name, size, code, text}]``; a refused file fails nothing.
  A message without text none of whose files was taken is left out; a question like that is a 422 with ``files_refused``.
- ``GET /api/v1/support/limits``: which files it takes (``SupportLimitsOut``).
- ``GET /api/v1/support/requests/{id}?wait=``: where it stands (long polling up to ``wait`` seconds).
- ``POST /api/v1/support/requests/{id}/cancel``.
With the agent's check on (#319, services/support_check.py) a request may also end ``refused`` or ``check_failed``: its
``answer`` is then what to tell the asker, ``also_refused`` names further messages of the batch the check kept out.
401 without a valid key (checked before the body is read), 403 switched off, 429 over its limits (Retry-After).

For people of the project (members; services/access.py): the agents, their permissions, limits, webhook and key.
"""

from __future__ import annotations

import json
import re
from typing import Literal

from fastapi import APIRouter, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.datastructures import FormData, UploadFile

from ..models import SupportAgent
from ..schemas import (
    SupportAgentCreate,
    SupportAgentOut,
    SupportAgentUpdate,
    SupportAskForm,
    SupportAskOut,
    SupportCheckKey,
    SupportCheckStats,
    SupportKeyOut,
    SupportLimitsOut,
    SupportMessagesFilesOut,
    SupportMessagesForm,
    SupportMessagesIn,
    SupportMessagesOut,
    SupportRefusedOut,
    SupportRequestIn,
    SupportRequestOut,
    SupportRequestRow,
)
from ..services import projects as project_service
from ..services import support as support_service
from ..services import support_files
from ..services.errors import ServiceError
from .deps import Runs, Session

router = APIRouter(prefix="/api", tags=["support"])


# --- from outside -------------------------------------------------------------------------------------------------


FILES_OF = re.compile(r"files\[(\d{1,3})\]")
NOTHING_LEFT = "There is no text, and none of the files was accepted."


def _json(out: BaseModel, status: int) -> JSONResponse:
    return JSONResponse(out.model_dump(mode="json"), status_code=status, headers={"Cache-Control": "no-store"})


def _answer(request, status: int = 200) -> JSONResponse:
    return _json(support_service.out(request), status)


def _checked[T: BaseModel](model: type[T], values: object) -> T:
    """As FastAPI checks a body: the endpoints read it themselves, only after the key."""
    try:
        return model.model_validate(values)
    except ValidationError as exc:
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])} for e in exc.errors()], body=values) from None


def _parsed(text: str | bytes) -> object:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise RequestValidationError([{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error", "input": {}, "ctx": {"error": str(exc)}}]) from None


def _multipart(request: Request) -> bool:
    return request.headers.get("content-type", "").split(";")[0].strip().lower() == "multipart/form-data"


def _uploads(form: FormData, message_of) -> list[support_files.Upload]:
    """The form's files, each with its message's position and its own among that message's files."""
    found: list[support_files.Upload] = []
    count: dict[int, int] = {}
    for field, value in form.multi_items():
        if not isinstance(value, UploadFile):
            continue
        n, ref = message_of(field)
        found.append(support_files.Upload(name=value.filename or "file", source=value.file, size=value.size or 0, message=n, message_id=ref, file=count.get(n, 0)))
        count[n] = count.get(n, 0) + 1
    return found


def _form(request: Request):
    return request.form(max_files=100 * support_files.MAX_FILES, max_fields=20)


@router.get("/v1/support/limits", response_model=SupportLimitsOut)
async def limits(session: Session, authorization: str | None = Header(default=None)) -> JSONResponse:
    return _json(support_files.limits(await support_service.caller(session, authorization)), 200)


@router.post("/v1/support/requests", response_model=SupportRequestOut, status_code=202)
async def ask(http: Request, session: Session, runs: Runs, authorization: str | None = Header(default=None)) -> JSONResponse:
    agent = await support_service.caller(session, authorization)
    await session.commit()  # no transaction is held while the body comes in
    if _multipart(http):
        async with _form(http) as form:
            return await _ask_with_files(form, session, runs, agent)
    body = _checked(SupportRequestIn, _parsed(await http.body()))
    request = await runs.support.ask(session, agent, body.question, body.conversation)
    if body.wait:
        request = await runs.support.wait(session, request, body.wait)
    return _answer(request, 202)


async def _ask_with_files(form: FormData, session: Session, runs: Runs, agent: SupportAgent) -> JSONResponse:
    def message_of(field: str) -> tuple[int, str]:
        if field != "file":
            raise ServiceError(f"Send the files as form fields named file, not {field[:50]}.", 422)
        return 0, ""

    body = _checked(SupportAskForm, {k: v for k, v in form.items() if not isinstance(v, UploadFile)})
    uploads = _uploads(form, message_of)
    if not body.question and not uploads:
        raise ServiceError("Give a question or a file.", 422)
    request = await runs.support.ask(session, agent, body.question, body.conversation, uploads)
    taken, refused = support_files.report(agent, uploads)
    if request is None:
        return JSONResponse({"detail": NOTHING_LEFT, "files": [], "files_refused": [r.model_dump(mode="json") for r in refused]}, status_code=422, headers={"Cache-Control": "no-store"})
    if body.wait:
        request = await runs.support.wait(session, request, body.wait)
    return _json(SupportAskOut(**support_service.out(request).model_dump(), files=taken, files_refused=refused), 202)


@router.post("/v1/support/messages", response_model=SupportMessagesOut, status_code=202)
async def messages(http: Request, session: Session, runs: Runs, authorization: str | None = Header(default=None)) -> JSONResponse:
    agent = await support_service.caller(session, authorization)
    await session.commit()  # no transaction is held while the body comes in
    if _multipart(http):
        async with _form(http) as form:
            return await _messages_with_files(form, session, runs, agent)
    return _json(await _messages(_checked(SupportMessagesIn, _parsed(await http.body())), session, runs, agent), 202)


async def _messages_with_files(form: FormData, session: Session, runs: Runs, agent: SupportAgent) -> JSONResponse:
    payload = form.get("payload")
    if not isinstance(payload, str):
        raise ServiceError("Give the messages as JSON in the form field payload.", 422)
    body = _checked(SupportMessagesForm, _parsed(payload))

    def message_of(field: str) -> tuple[int, str]:
        found = FILES_OF.fullmatch(field)
        if found is None or int(found[1]) >= len(body.messages):
            raise ServiceError(f"Name each file's field files[<n>], n being the position of its message from 0, not {field[:50]}.", 422)
        return int(found[1]), body.messages[int(found[1])].id.strip()

    uploads = _uploads(form, message_of)
    with_files = {u.message for u in uploads}
    if any(not m.text and i not in with_files for i, m in enumerate(body.messages)):
        raise ServiceError("Each message needs a text or a file.", 422)
    out = await _messages(body, session, runs, agent, uploads)
    taken, refused = support_files.report(agent, uploads)
    return _json(SupportMessagesFilesOut(**out.model_dump(), files=taken, files_refused=refused), 202)


async def _messages(body: SupportMessagesIn, session: Session, runs: Runs, agent: SupportAgent, uploads: list[support_files.Upload] | None = None) -> SupportMessagesOut:
    stored, request, limited = await runs.support.messages(session, agent, body.conversation.strip(), body.messages, answer=body.answer, uploads=uploads or ())
    if request is not None and body.wait:
        request = await runs.support.wait(session, request, body.wait)
    return SupportMessagesOut(
        stored=len(stored), request=support_service.out(request) if request is not None else None, limited=str(limited) if limited else "",
        retry_after=int((limited.headers or {}).get("Retry-After", 0)) if limited else 0,
    )  # fmt: skip


@router.get("/v1/support/requests/{request_id}", response_model=SupportRequestOut)
async def status(request_id: str, session: Session, runs: Runs, wait: int = Query(default=0, ge=0, le=60), authorization: str | None = Header(default=None)) -> JSONResponse:
    agent = await support_service.caller(session, authorization)
    request = await support_service.request(session, agent, request_id)
    return _answer(await runs.support.wait(session, request, wait))


@router.post("/v1/support/requests/{request_id}/cancel", response_model=SupportRequestOut)
async def cancel(request_id: str, session: Session, runs: Runs, authorization: str | None = Header(default=None)) -> JSONResponse:
    agent = await support_service.caller(session, authorization)
    request = await support_service.request(session, agent, request_id)
    return _answer(await runs.support.cancel(session, request))


# --- for people of the project ------------------------------------------------------------------------------------


@router.get("/projects/{project_id}/support-agents", response_model=list[SupportAgentOut])
async def list_agents(project_id: int, session: Session) -> list[SupportAgentOut]:
    return [SupportAgentOut.model_validate(a) for a in await support_service.list_for_project(session, project_id)]


@router.post("/projects/{project_id}/support-agents", response_model=SupportAgentOut, status_code=201)
async def create_agent(project_id: int, body: SupportAgentCreate, session: Session) -> SupportAgentOut:
    project = await project_service.get(session, project_id)
    agent, key = await support_service.create(session, project.id, body)
    return SupportAgentOut.model_validate(agent).model_copy(update={"key": key})


@router.get("/projects/{project_id}/support-agents/{agent_id}", response_model=SupportAgentOut)
async def get_agent(project_id: int, agent_id: int, session: Session) -> SupportAgentOut:
    return SupportAgentOut.model_validate(await support_service.get(session, project_id, agent_id))


@router.patch("/projects/{project_id}/support-agents/{agent_id}", response_model=SupportAgentOut)
async def update_agent(project_id: int, agent_id: int, body: SupportAgentUpdate, session: Session) -> SupportAgentOut:
    agent = await support_service.get(session, project_id, agent_id)
    return SupportAgentOut.model_validate(await support_service.update(session, agent, body))


@router.delete("/projects/{project_id}/support-agents/{agent_id}", status_code=204)
async def delete_agent(project_id: int, agent_id: int, session: Session) -> None:
    await support_service.delete(session, await support_service.get(session, project_id, agent_id))


@router.post("/projects/{project_id}/support-agents/{agent_id}/key", response_model=SupportKeyOut)
async def new_key(project_id: int, agent_id: int, session: Session) -> SupportKeyOut:
    agent = await support_service.get(session, project_id, agent_id)
    return SupportKeyOut(key=await support_service.new_key(session, agent))


@router.delete("/projects/{project_id}/support-agents/{agent_id}/key", status_code=204)
async def revoke_key(project_id: int, agent_id: int, session: Session) -> None:
    await support_service.revoke_key(session, await support_service.get(session, project_id, agent_id))


@router.get("/projects/{project_id}/support-agents/{agent_id}/requests", response_model=list[SupportRequestRow])
async def list_requests(project_id: int, agent_id: int, session: Session, runs: Runs, limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0)) -> list[SupportRequestRow]:
    agent = await support_service.get(session, project_id, agent_id)
    rows = [await runs.support.current(session, r) for r in await support_service.requests(session, agent, limit, offset)]
    files = await support_files.of_requests(session, [r.id for r in rows])
    return [support_service.row_out(r, files.get(r.id, [])) for r in rows]


@router.put("/projects/{project_id}/support-agents/{agent_id}/check-key", response_model=SupportAgentOut)
async def set_check_key(project_id: int, agent_id: int, body: SupportCheckKey, session: Session) -> SupportAgentOut:
    agent = await support_service.get(session, project_id, agent_id)
    return SupportAgentOut.model_validate(await support_service.set_check_key(session, agent, body.key))


@router.get("/projects/{project_id}/support-agents/{agent_id}/check-stats", response_model=SupportCheckStats)
async def check_stats(project_id: int, agent_id: int, session: Session, days: int = Query(default=30, ge=1, le=366)) -> SupportCheckStats:
    return await support_service.check_stats(session, await support_service.get(session, project_id, agent_id), days)


@router.get("/projects/{project_id}/support-agents/{agent_id}/refused", response_model=SupportRefusedOut)
async def list_refused(
    project_id: int, agent_id: int, session: Session, days: int = Query(default=30, ge=1, le=366), status: Literal["", "refused", "check_failed"] = "",
    category: str = Query(default="", max_length=40), limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
) -> SupportRefusedOut:  # fmt: skip
    agent = await support_service.get(session, project_id, agent_id)
    return await support_service.refused(session, agent, days=days, status=status, category=category, limit=limit, offset=offset)
