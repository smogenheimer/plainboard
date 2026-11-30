"""Epics (#47): a larger goal that holds tickets, referred to as E<number>.

An epic has the statuses and priorities of tickets and its own order (the epics table). A ticket belongs to at most
one epic (tasks.epic_id). An epic's progress is its tickets in done (archived ones too) of its tickets on the board
and its archived done ones; a ticket archived without being done (e.g. back into the ideas) no longer counts.
Nothing moves an epic by itself: when its last open ticket goes to done, the manager is told (``ticket_done``) and
moves it. Deleting an epic leaves its tickets without one.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import Epic, InboxItem, Project, Task, TaskStatus, utcnow
from ..schemas import EpicCreate, EpicOut
from .errors import NotFound, ServiceError

STATUSES = [s.value for s in TaskStatus]
PRIORITIES = ("low", "medium", "high", "urgent")
REF = re.compile(r"^#?e?(\d+)$", re.IGNORECASE)
STEP = 1024.0


def ref(epic: Epic) -> str:
    return f"E{epic.number}"


async def list_epics(
    session: AsyncSession, project_id: int, *, archived: bool | None = False, status: str | None = None, priority: str | None = None, query: str | None = None
) -> list[Epic]:
    """In the table's order. ``archived``: None = all, True = only archived ones."""
    q = select(Epic).where(Epic.project_id == project_id)
    if archived is not None:
        q = q.where(Epic.archived_at.is_not(None) if archived else Epic.archived_at.is_(None))
    if status:
        q = q.where(Epic.status == status)
    if priority:
        q = q.where(Epic.priority == priority)
    if query:
        like = f"%{query}%"
        q = q.where(or_(Epic.title.ilike(like), Epic.description.ilike(like)))
    return list(await session.scalars(q.order_by(Epic.position, Epic.number)))


async def refs(session: AsyncSession, project_id: int) -> dict[int, str]:
    return {e.id: ref(e) for e in await list_epics(session, project_id, archived=None)}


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
    bus.publish(project_id, "epics.updated", {})


def _title(title: str) -> str:
    title = " ".join((title or "").split())
    if not title:
        raise ServiceError("An epic needs a title")
    if len(title) > 200:
        raise ServiceError("An epic's title has at most 200 characters")
    return title


def _check(fields: dict[str, Any]) -> None:
    if fields.get("status") is not None and fields["status"] not in STATUSES:
        raise ServiceError(f"Unknown status: {fields['status']} (one of {', '.join(STATUSES)})")
    if fields.get("priority") is not None and fields["priority"] not in PRIORITIES:
        raise ServiceError(f"Unknown priority: {fields['priority']} (one of {', '.join(PRIORITIES)})")


async def create(session: AsyncSession, project_id: int, items: list[EpicCreate]) -> list[Epic]:
    """New epics go to the end of the table."""
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFound("Project not found")
    last = await session.scalar(select(func.max(Epic.position)).where(Epic.project_id == project_id)) or 0.0
    epics = []
    for item in items:
        _check(item.model_dump())
        project.epic_counter = (project.epic_counter or 0) + 1
        last += STEP
        epic = Epic(
            project_id=project_id, number=project.epic_counter, title=_title(item.title), description=item.description or "",
            status=item.status, priority=item.priority, position=last,
        )
        session.add(epic)
        epics.append(epic)
    await session.commit()
    await publish(session, project_id)
    return epics


def _apply(epic: Epic, fields: dict[str, Any]) -> None:
    _check(fields)
    if fields.get("title") is not None:
        epic.title = _title(fields["title"])
    if fields.get("description") is not None:
        epic.description = fields["description"]
    for key in ("status", "priority"):
        if fields.get(key) is not None:
            setattr(epic, key, fields[key])
    if fields.get("archived") is not None:
        epic.archived_at = (epic.archived_at or utcnow()) if fields["archived"] else None


async def update(session: AsyncSession, epic: Epic, **fields: Any) -> Epic:
    _apply(epic, fields)
    await session.commit()
    await publish(session, epic.project_id)
    return epic


async def update_many(session: AsyncSession, epics: list[Epic], **fields: Any) -> list[Epic]:
    for epic in epics:
        _apply(epic, fields)
    await session.commit()
    if epics:
        await publish(session, epics[0].project_id)
    return epics


async def reorder(session: AsyncSession, project_id: int, ids: list[int]) -> list[Epic]:
    """Puts these epics at the top of the table in this order; the others keep theirs below them."""
    epics = await list_epics(session, project_id, archived=None)
    by_id = {e.id: e for e in epics}
    unknown = [i for i in ids if i not in by_id]
    if unknown:
        raise NotFound("Epic not found")
    first = list(dict.fromkeys(ids))
    order = [by_id[i] for i in first] + [e for e in epics if e.id not in set(first)]
    for n, epic in enumerate(order, 1):
        epic.position = n * STEP
    await session.commit()
    await publish(session, project_id)
    return await list_epics(session, project_id)


async def delete(session: AsyncSession, epics: list[Epic]) -> None:
    """Their tickets stay, without an epic."""
    if not epics:
        return
    project_id = epics[0].project_id
    ids = [e.id for e in epics]
    tasks = list(await session.scalars(select(Task.id).where(Task.epic_id.in_(ids))))
    if tasks:  # explicitly: SQLite does not always enforce ON DELETE SET NULL
        await session.execute(sql_update(Task).where(Task.epic_id.in_(ids)).values(epic_id=None, updated_at=Task.updated_at))
    for epic in epics:
        await session.delete(epic)
    await session.commit()
    await publish(session, project_id)
    from . import board as board_service

    for task_id in tasks:
        await board_service.publish_task_id(session, task_id)


async def find(session: AsyncSession, project_id: int, given: str) -> Epic:
    """An epic by reference (E3, 3) or title (case-insensitive)."""
    given = " ".join((given or "").split())
    epics = await list_epics(session, project_id, archived=None)
    if m := REF.match(given):
        for epic in epics:
            if epic.number == int(m.group(1)):
                return epic
    for epic in epics:
        if epic.title.lower() == given.lower():
            return epic
    known = ", ".join(f"{ref(e)} {e.title}" for e in epics if not e.archived_at)[:600] or "none"
    raise ServiceError(f'No epic "{given}" (epics: {known})')


async def resolve(session: AsyncSession, project_id: int, given: str) -> int | None:
    """An epic's id by reference or title; "" = none."""
    if not " ".join((given or "").split()):
        return None
    return (await find(session, project_id, given)).id


async def check_for(session: AsyncSession, project_id: int, epic_id: int) -> None:
    await get(session, project_id, epic_id)


def line(epic: Epic, done: int, total: int) -> str:
    share = f" ({round(100 * done / total)}%)" if total else ""
    archived = ", archived" if epic.archived_at else ""
    return f"{ref(epic)} [{epic.status}{archived}] ({epic.priority}) {epic.title}: {done}/{total} tickets done{share}"


async def ticket_line(session: AsyncSession, task: Task) -> str:
    """The epic line of a ticket's brief (get_task); "" without one."""
    if not task.epic_id:
        return ""
    epic = await session.get(Epic, task.epic_id)
    if epic is None:
        return ""
    done, total = (await progress(session, task.project_id)).get(epic.id, (0, 0))
    return f"Epic: {line(epic, done, total)}"


async def text(session: AsyncSession, epic: Epic) -> str:
    """An epic with its description and its tickets (get_epic)."""
    done, total = (await progress(session, epic.project_id)).get(epic.id, (0, 0))
    tasks = list(await session.scalars(select(Task).where(Task.epic_id == epic.id).order_by(Task.number)))
    lines = [line(epic, done, total)]
    if epic.description.strip():
        lines += ["", epic.description.strip()]
    lines += ["", "Tickets:" if tasks else "No tickets yet."]
    lines += [f"#{t.number} [{t.status}{', archived' if t.archived_at else ''}] ({t.priority}) {t.title}" for t in tasks]
    return "\n".join(lines)


async def ticket_done(session: AsyncSession, task: Task) -> None:
    """The ticket just went to done: if it was the last open ticket of an epic that is not done, the manager is told
    (in the same transaction, with its next turn; nobody is woken). The manager moves the epic; nothing does by itself."""
    if not task.epic_id:
        return
    await session.flush()
    # Locked until the commit (PostgreSQL; SQLite has one writer anyway): two tickets done at once count each other.
    epic = await session.get(Epic, task.epic_id, with_for_update=True)
    if epic is None or epic.status == TaskStatus.DONE or epic.archived_at:
        return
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
    """Epics not done yet with their progress, for get_board_summary."""
    counts = await progress(session, project_id)
    return [line(e, *counts.get(e.id, (0, 0))) for e in await list_epics(session, project_id) if e.status != TaskStatus.DONE]
