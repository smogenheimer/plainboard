"""Epics (#47): a larger goal that holds tickets, referred to as E<number>.

A ticket belongs to at most one epic (tasks.epic_id). An epic's progress is its tickets in done (archived ones too) of
its tickets on the board and its archived done ones; a ticket archived without being done (e.g. back into the ideas)
no longer counts. Nothing closes an epic by itself: when its last open ticket goes to done, the manager is told
(``ticket_done``) and moves it to done. Deleting an epic leaves its tickets without one.
"""

from __future__ import annotations

import re

from sqlalchemy import case, func, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import Epic, InboxItem, Project, Task, TaskStatus
from ..schemas import EpicOut
from .errors import NotFound, ServiceError

STATUSES = ("open", "done")
REF = re.compile(r"^#?e?(\d+)$", re.IGNORECASE)


def ref(epic: Epic) -> str:
    return f"E{epic.number}"


async def list_epics(session: AsyncSession, project_id: int) -> list[Epic]:
    """Open ones first, newest first within each."""
    epics = await session.scalars(select(Epic).where(Epic.project_id == project_id).order_by(Epic.number.desc()))
    return sorted(epics, key=lambda e: e.status != "open")


async def refs(session: AsyncSession, project_id: int) -> dict[int, str]:
    return {e.id: ref(e) for e in await list_epics(session, project_id)}


async def get(session: AsyncSession, project_id: int, epic_id: int) -> Epic:
    epic = await session.get(Epic, epic_id)
    if epic is None or epic.project_id != project_id:
        raise NotFound("Epic not found")
    return epic


async def progress(session: AsyncSession, project_id: int) -> dict[int, tuple[int, int]]:
    """Epic id -> (done, total) of the project's epics that hold tickets."""
    counted = or_(Task.archived_at.is_(None), Task.status == TaskStatus.DONE)
    done = func.sum(case((Task.status == TaskStatus.DONE, 1), else_=0))
    rows = await session.execute(
        select(Task.epic_id, done, func.count()).where(Task.project_id == project_id, Task.epic_id.is_not(None), counted).group_by(Task.epic_id)
    )
    return {epic_id: (int(d or 0), int(n)) for epic_id, d, n in rows.all()}


async def outs(session: AsyncSession, project_id: int, epics: list[Epic]) -> list[EpicOut]:
    counts = await progress(session, project_id)
    out = []
    for epic in epics:
        item = EpicOut.model_validate(epic)
        item.ref = ref(epic)
        item.done, item.total = counts.get(epic.id, (0, 0))
        out.append(item)
    return out


async def publish(session: AsyncSession, project_id: int) -> None:
    epics = await outs(session, project_id, await list_epics(session, project_id))
    bus.publish(project_id, "epics.updated", {"epics": [e.model_dump(mode="json") for e in epics]})


def _title(title: str) -> str:
    title = " ".join((title or "").split())
    if not title:
        raise ServiceError("An epic needs a title")
    if len(title) > 200:
        raise ServiceError("An epic's title has at most 200 characters")
    return title


async def create(session: AsyncSession, project_id: int, title: str, description: str = "") -> Epic:
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFound("Project not found")
    project.epic_counter = (project.epic_counter or 0) + 1
    epic = Epic(project_id=project_id, number=project.epic_counter, title=_title(title), description=description or "", status="open")
    session.add(epic)
    await session.commit()
    await publish(session, project_id)
    return epic


async def update(session: AsyncSession, epic: Epic, *, title: str | None = None, description: str | None = None, status: str | None = None) -> Epic:
    if title is not None:
        epic.title = _title(title)
    if description is not None:
        epic.description = description
    if status is not None:
        if status not in STATUSES:
            raise ServiceError(f"An epic is {' or '.join(STATUSES)}")
        epic.status = status
    await session.commit()
    await publish(session, epic.project_id)
    return epic


async def delete(session: AsyncSession, epic: Epic) -> None:
    """Its tickets stay, without an epic."""
    project_id = epic.project_id
    ids = list(await session.scalars(select(Task.id).where(Task.epic_id == epic.id)))
    if ids:  # explicitly: SQLite does not always enforce ON DELETE SET NULL
        await session.execute(sql_update(Task).where(Task.epic_id == epic.id).values(epic_id=None, updated_at=Task.updated_at))
    await session.delete(epic)
    await session.commit()
    await publish(session, project_id)
    from . import board as board_service

    for task_id in ids:
        await board_service.publish_task_id(session, task_id)


async def resolve(session: AsyncSession, project_id: int, given: str) -> int | None:
    """An epic by reference (E3, 3) or title (case-insensitive); "" = none."""
    given = " ".join((given or "").split())
    if not given:
        return None
    epics = await list_epics(session, project_id)
    if m := REF.match(given):
        for epic in epics:
            if epic.number == int(m.group(1)):
                return epic.id
    for epic in epics:
        if epic.title.lower() == given.lower():
            return epic.id
    known = ", ".join(f"{ref(e)} {e.title}" for e in epics if e.status == "open") or "none open"
    raise ServiceError(f'No epic "{given}" (epics: {known})')


async def check_for(session: AsyncSession, project_id: int, epic_id: int) -> None:
    await get(session, project_id, epic_id)


def line(epic: Epic, done: int, total: int) -> str:
    return f"{ref(epic)} {epic.title} [{epic.status}] {done}/{total} done"


async def ticket_line(session: AsyncSession, task: Task) -> str:
    """The epic line of a ticket's brief (get_task); "" without one."""
    if not task.epic_id:
        return ""
    epic = await session.get(Epic, task.epic_id)
    if epic is None:
        return ""
    done, total = (await progress(session, task.project_id)).get(epic.id, (0, 0))
    return f"Epic: {line(epic, done, total)}"


async def ticket_done(session: AsyncSession, task: Task) -> None:
    """The ticket just went to done: if it was its open epic's last open ticket, the manager is told (in the same
    transaction, with its next turn; nobody is woken). The manager moves the epic to done; nothing closes it by itself."""
    if not task.epic_id:
        return
    epic = await session.get(Epic, task.epic_id)
    if epic is None or epic.status != "open":
        return
    await session.flush()
    done, total = (await progress(session, task.project_id)).get(epic.id, (0, 0))
    if total == 0 or done < total:
        return
    from . import agents as agent_service

    try:
        manager = await agent_service.get_manager(session, task.project_id)
    except ServiceError:
        return
    session.add(
        InboxItem(
            agent_id=manager.id,
            text=f"Epic {ref(epic)} ({epic.title}): all {total} tickets are done, the last was #{task.number}. "
            f'If the goal is reached, move it to done (update_epic epic="{ref(epic)}" status="done"); otherwise add the tickets it still needs.',
        )
    )


async def on_board(session: AsyncSession, project_id: int) -> list[str]:
    """Open epics with their progress, for get_board_summary."""
    counts = await progress(session, project_id)
    return [line(e, *counts.get(e.id, (0, 0))) for e in await list_epics(session, project_id) if e.status == "open"]

