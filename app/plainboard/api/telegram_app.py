"""The Telegram Mini App's API (#26): status and requests with their evidence, answered in place.

Reached from the public internet through a reverse proxy that forwards only ``/tg``, ``/assets`` and
``/api/telegram/app/*``. No cookie: every request carries Telegram's signed ``initData``
(``X-Telegram-Init-Data``), and only the linked admin's passes (``telegram.app_user``).
"""

from __future__ import annotations

from fastapi import APIRouter, Header, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..models import Attachment, Decision, DecisionStatus, Project, Task, User
from ..schemas import AttachmentOut, DecisionAnswer, DecisionOut
from ..services import board as board_service
from ..services import decisions as decision_service
from ..services import health as health_service
from ..services import telegram as telegram_service
from ..services import users as user_service
from ..services.errors import NotFound
from . import tasks as tasks_api
from .deps import Runs, Session

router = APIRouter(prefix="/api/telegram/app", tags=["telegram"])


class AppProject(BaseModel):
    id: int
    name: str
    running: int
    asked: int
    later: int


class AppRequest(BaseModel):
    decision: DecisionOut
    project_id: int
    project: str
    task_id: int
    task_number: int
    task_title: str
    attachments: list[AttachmentOut] = Field(default_factory=list)  # the ticket's, with their versions (#21)


class AppAlert(BaseModel):
    text: str  # health.describe: the app has no words of its own for them
    blocking: bool


class AppOverview(BaseModel):
    user: str
    alerts: list[AppAlert]
    projects: list[AppProject]
    requests: list[AppRequest]
    web_url: str = ""


async def _user(session, init_data: str | None) -> User:
    return await telegram_service.app_user(session, init_data or "")


@router.get("/overview", response_model=AppOverview)
async def overview(session: Session, runs: Runs, x_telegram_init_data: str | None = Header(default=None)) -> AppOverview:
    user = await _user(session, x_telegram_init_data)
    projects = list(await session.scalars(select(Project).where(Project.system.is_(False)).order_by(Project.name)))
    counts = {name: (running, asked, later) for name, running, asked, later in await telegram_service.per_project(session)}
    out: list[AppRequest] = []
    q = (
        select(Decision, Task, Project)
        .join(Task, Task.id == Decision.task_id)
        .join(Project, Project.id == Decision.project_id)
        .where(Decision.status.in_((DecisionStatus.OPEN, DecisionStatus.ANNOUNCED)))
        .order_by(Decision.status.desc(), Decision.created_at)
    )
    for decision, task, project in (await session.execute(q)).all():
        files = board_service.attachment_outs(await board_service.list_attachments(session, task.id))
        out.append(AppRequest(decision=await board_service.decision_out(session, decision), project_id=project.id, project=project.name, task_id=task.id,
                              task_number=task.number, task_title=task.title, attachments=files))  # fmt: skip
    return AppOverview(
        user=user.name,
        alerts=[AppAlert(text=health_service.describe(i), blocking=i.blocking) for i in (await health_service.check(session, runs.runners, None)).issues],
        projects=[AppProject(id=p.id, name=p.name, running=counts[p.name][0], asked=counts[p.name][1], later=counts[p.name][2]) for p in projects if p.name in counts],
        requests=out,
        web_url=(await telegram_service.view(session))["web_url"],
    )


@router.get("/attachments/{attachment_id}")
async def attachment(attachment_id: int, session: Session, x_telegram_init_data: str | None = Header(default=None), init: str | None = Query(None),
                     w: int | None = Query(None, ge=1, le=4000)) -> FileResponse:  # fmt: skip
    """A file of a ticket. An <img> sends no header: the page passes initData as ``init`` then."""
    await _user(session, x_telegram_init_data or init)
    if await session.get(Attachment, attachment_id) is None:
        raise NotFound("Attachment not found")
    return await tasks_api.download(attachment_id, session, inline=True, w=w)


@router.post("/decisions/{decision_id}/answer", response_model=DecisionOut)
async def answer(decision_id: int, body: DecisionAnswer, session: Session, runs: Runs, x_telegram_init_data: str | None = Header(default=None)) -> DecisionOut:
    user = await _user(session, x_telegram_init_data)
    decision = await decision_service.get(session, decision_id)
    author = await user_service.author(session, user, decision.project_id)
    await decision_service.respond(session, runs, decision, option_index=body.option_index, text=body.text, author=author, attachment_ids=body.attachment_ids, user=user)
    return DecisionOut.model_validate(decision)
