"""Signals (#227, services/signals.py): scripts and services report to a project's manager.

From outside, with a signal key of the project (``Authorization: Bearer pbs_...``), write only:
- ``POST /api/v1/signals``: JSON ``{title, text, severity: info|warn|error, category, source, dedupe_key}`` or
  multipart with the same fields and up to 10 files (``file``; ``text`` may come as a file too). Answer:
  ``{id, deduplicated, count}`` (201 new, 200 a repeat); ``id`` null: a rule of the manager dropped it. 401 without a
  valid key, 413 too many or too large files, 422 no title or an unknown severity, 429 over the key's limits.

For people (services/access.py): the inbox of a project, its keys (owners revoke and create), and handling signals.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from ..models import SignalKey
from ..schemas import AttachmentOut, SignalDetail, SignalIdsIn, SignalKeyIn, SignalKeyOut, SignalOut, SignalPage, SignalTicketIn, TaskOut
from ..services import board as board_service
from ..services import settings as settings_service
from ..services import signals as signal_service
from ..services.errors import ServiceError
from .deps import Session, Who
from .docs_public import _origin

router = APIRouter(prefix="/api", tags=["signals"])

FIELDS = ("title", "text", "severity", "category", "source", "dedupe_key")


@router.post("/v1/signals")
async def send_signal(request: Request, session: Session) -> JSONResponse:
    key = await signal_service.sender(session, request.headers.get("authorization"))
    project_id, key_id, key_name = key.project_id, key.id, key.name
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    files: list[signal_service.Upload] = []
    if kind == "multipart/form-data" or kind == "application/x-www-form-urlencoded":
        form = await request.form(max_files=signal_service.MAX_FILES + 1)
        values: dict[str, str] = {}
        for name in FIELDS:
            value = form.get(name)
            if isinstance(value, UploadFile):  # curl -F text=@report.md
                value = (await value.read(signal_service.MAX_BODY * 4 + 1)).decode("utf-8", "replace")
            values[name] = value or ""
        files = [signal_service.Upload(f.filename or "file", f.content_type or "application/octet-stream", f.file) for f in form.getlist("file") if isinstance(f, UploadFile)]
    else:
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            raise ServiceError("The body is neither JSON nor a form.", 422) from None
        if not isinstance(body, dict):
            raise ServiceError("The body must be a JSON object.", 422)
        values = {name: str(body.get(name) or "") for name in FIELDS}
    data = signal_service.SignalIn(**values)
    received = await signal_service.add(session, project_id, data, source=key_name, key_id=key_id, files=files)
    if received.signal is None:
        return JSONResponse({"id": None, "deduplicated": False, "count": 0, "dropped": True})
    answer = {"id": received.signal.id, "deduplicated": received.deduplicated, "count": received.signal.count}
    if received.files_skipped:
        answer["files_skipped"] = received.files_skipped
    return JSONResponse(answer, status_code=200 if received.deduplicated else 201)


# --- the inbox, for people ---------------------------------------------------------------------------------------


async def _note_origin(session, request: Request) -> None:  # noqa: ANN001
    """Where people open PlainBoard: the manager's key tool names that address for the scripts."""
    origin = _origin(request)
    if await settings_service.get(session, "public_origin") != origin:
        await settings_service.update(session, {"public_origin": origin}, managed=True)


@router.get("/projects/{project_id}/signals", response_model=SignalPage)
async def list_signals(
    project_id: int, request: Request, session: Session, status: str = Query(default="", pattern="^(|new|read)$"), severity: str = Query(default="", max_length=10),
    category: str | None = Query(default=None, max_length=80), source: str | None = Query(default=None, max_length=200), q: str = Query(default="", max_length=200),
    offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=200),
) -> SignalPage:  # fmt: skip
    f = signal_service.Filter(status=status, severity=severity, category=category, source=source, query=q)
    items, total = await signal_service.listing(session, project_id, f, offset, limit)
    counts = await signal_service.file_counts(session, [s.id for s in items])
    categories, _ = await signal_service.grouped(session, project_id, signal_service.Filter(), "category", 100)
    sources, _ = await signal_service.grouped(session, project_id, signal_service.Filter(), "source", 100)
    page = SignalPage(
        items=[SignalOut.model_validate(s).model_copy(update={"files": counts.get(s.id, 0)}) for s in items], total=total,
        counts=await signal_service.open_counts(session, project_id), categories=sorted(v for v, *_ in categories if v), sources=sorted(v for v, *_ in sources if v),
    )  # fmt: skip
    await _note_origin(session, request)
    return page


@router.get("/projects/{project_id}/signals/count")
async def count_signals(project_id: int, session: Session) -> dict[str, int]:
    """For the menu's counter: how many signals are in the inbox, per severity."""
    return await signal_service.open_counts(session, project_id)


@router.get("/projects/{project_id}/signals/{signal_id}", response_model=SignalDetail)
async def get_signal(project_id: int, signal_id: int, session: Session) -> SignalDetail:
    signal = await signal_service.get(session, project_id, signal_id)
    attachments = await signal_service.files(session, [signal.id])
    return SignalDetail.model_validate({**SignalOut.model_validate(signal).model_dump(), "files": len(attachments), "body": signal.body, "attachments": [AttachmentOut.model_validate(a) for a in attachments]})


@router.post("/projects/{project_id}/signals/ticket", response_model=TaskOut)
async def signals_to_ticket(project_id: int, body: SignalTicketIn, session: Session, who: Who) -> TaskOut:
    """A ticket of these signals (or ``ticket_number``'s comment): their text and files go there, they are deleted."""
    task, _, _ = await signal_service.to_ticket(session, project_id, signal_service.Filter(ids=body.ids), title=body.title, ticket_number=body.ticket_number, by=who.user)
    return (await board_service.task_outs(session, [task]))[0]


@router.post("/projects/{project_id}/signals/close", status_code=204)
async def close_signals(project_id: int, body: SignalIdsIn, session: Session) -> Response:
    """Seen or dismissed: deleted with their files."""
    await signal_service.dismiss(session, project_id, signal_service.Filter(ids=body.ids))
    return Response(status_code=204)


# --- keys ----------------------------------------------------------------------------------------------------------


@router.get("/projects/{project_id}/signal-keys", response_model=list[SignalKeyOut])
async def list_keys(project_id: int, session: Session) -> list[SignalKeyOut]:
    return [_key_out(k) for k in await signal_service.keys(session, project_id)]


@router.post("/projects/{project_id}/signal-keys", response_model=SignalKeyOut, status_code=201)
async def create_key(project_id: int, body: SignalKeyIn, session: Session, who: Who) -> SignalKeyOut:
    """The answer carries the key itself, this once."""
    key, secret = await signal_service.create_key(session, project_id, body.label, body.expires_at, who.name)
    return _key_out(key).model_copy(update={"key": secret})


@router.delete("/projects/{project_id}/signal-keys/{key_id}", status_code=204)
async def revoke_key(project_id: int, key_id: int, session: Session) -> Response:
    await signal_service.revoke_key(session, project_id, key_id)
    return Response(status_code=204)


def _key_out(key: SignalKey) -> SignalKeyOut:
    return SignalKeyOut(id=key.id, label=key.name, hint=key.hint, created_by=key.created_by, created_at=key.created_at, expires_at=key.expires_at, last_used_at=key.last_used_at)

