"""A project's own board columns inside the five statuses (#26), e.g. "Testing" under in_progress.

The statuses stay what agents, landing and automation work with: a column only sorts tickets of its status on the
board. A ticket whose status changes leaves its column (board._apply_update); a deleted column puts its tickets back
into the plain part of their status. Agents never change columns: the manager proposes (propose_board_columns), the
proposal is a decision on a ticket, and only the user's "Apply" carries it out (decisions.respond).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import BoardColumn, Task, TaskStatus, name_key
from ..schemas import BoardColumnOut
from .errors import NotFound, ServiceError

STATUSES = [s.value for s in TaskStatus]
NAME_MAX = 60
APPLY, DECLINE = 0, 1


def _order(column: BoardColumn) -> tuple[int, int, int]:
    return (STATUSES.index(column.status) if column.status in STATUSES else len(STATUSES), column.position, column.id)


async def list_columns(session: AsyncSession, project_id: int) -> list[BoardColumn]:
    return sorted(await session.scalars(select(BoardColumn).where(BoardColumn.project_id == project_id)), key=_order)


async def names(session: AsyncSession, project_id: int) -> dict[int, str]:
    return {c.id: c.name for c in await list_columns(session, project_id)}


async def get(session: AsyncSession, project_id: int, column_id: int) -> BoardColumn:
    column = await session.get(BoardColumn, column_id)
    if column is None or column.project_id != project_id:
        raise NotFound("Column not found")
    return column


def _clean(name: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise ServiceError("A column needs a name")
    if len(name) > NAME_MAX:
        raise ServiceError(f"A column name has at most {NAME_MAX} characters")
    return name


def _status(status: str) -> str:
    if status not in STATUSES:
        raise ServiceError(f"Unknown status: {status} (one of {', '.join(STATUSES)})")
    return status


def numbered(name: str, taken: set[str]) -> str:
    """``name``, or with a number if its key is taken ("Testing 2"); adds the key it gets to ``taken``."""
    new, n = name, 2
    while name_key(new) in taken:
        new, n = f"{name[: NAME_MAX - len(str(n)) - 1]} {n}", n + 1
    taken.add(name_key(new))
    return new


async def _check_free(session: AsyncSession, project_id: int, name: str, except_id: int | None = None) -> None:
    for column in await list_columns(session, project_id):
        if column.id != except_id and column.name_key == name_key(name):
            raise ServiceError(f'There is a column "{column.name}" already ({column.status})', 409)


async def publish(session: AsyncSession, project_id: int) -> None:
    columns = [BoardColumnOut.model_validate(c).model_dump(mode="json") for c in await list_columns(session, project_id)]
    bus.publish(project_id, "columns.updated", {"columns": columns})


async def _changed(session: AsyncSession, project_id: int, commit: bool, name: str = "") -> None:
    """``name``: the column's new name, which another request may have just taken (uq_board_columns_project_name_key)."""
    try:
        if commit:
            await session.commit()
        else:
            await session.flush()
    except IntegrityError:
        if not name:
            raise
        await session.rollback()
        raise ServiceError(f'There is a column "{name}" already', 409) from None
    if commit:
        await publish(session, project_id)


async def create(session: AsyncSession, project_id: int, status: str, name: str, *, commit: bool = True) -> BoardColumn:
    status, name = _status(status), _clean(name)
    await _check_free(session, project_id, name)
    last = await session.scalar(select(func.max(BoardColumn.position)).where(BoardColumn.project_id == project_id, BoardColumn.status == status))
    column = BoardColumn(project_id=project_id, status=status, name=name, position=(last or 0) + 1)
    session.add(column)
    await _changed(session, project_id, commit, name)
    return column


async def rename(session: AsyncSession, column: BoardColumn, name: str, *, commit: bool = True) -> BoardColumn:
    name = _clean(name)
    await _check_free(session, column.project_id, name, except_id=column.id)
    column.name = name
    project_id = column.project_id  # a rollback expires the column
    await _changed(session, project_id, commit, name)
    return column


async def delete(session: AsyncSession, column: BoardColumn, *, commit: bool = True) -> list[int]:
    """Its tickets go back into the plain part of their status. Returns their ids (their cards change)."""
    ids = list(await session.scalars(select(Task.id).where(Task.column_id == column.id)))
    if ids:  # explicitly: SQLite does not always enforce ON DELETE SET NULL
        await session.execute(update(Task).where(Task.column_id == column.id).values(column_id=None, updated_at=Task.updated_at))
    project_id = column.project_id
    await session.delete(column)
    await _changed(session, project_id, commit)
    if commit and ids:
        from . import board as board_service

        for task_id in ids:
            await board_service.publish_task_id(session, task_id)
    return ids


async def reorder(session: AsyncSession, project_id: int, status: str, ids: list[int]) -> list[BoardColumn]:
    """The columns of one status in this order (all of them, left to right)."""
    status = _status(status)
    of_status = {c.id: c for c in await list_columns(session, project_id) if c.status == status}
    if sorted(set(ids)) != sorted(of_status) or len(ids) != len(of_status):
        raise ServiceError(f"Give all columns of {status} once")
    for position, column_id in enumerate(ids, 1):
        of_status[column_id].position = position
    await _changed(session, project_id, True)
    return await list_columns(session, project_id)


async def resolve(session: AsyncSession, project_id: int, status: str, name: str) -> int | None:
    """A column of this status by name (case-insensitive); "" = the plain part."""
    name = " ".join((name or "").split())
    if not name:
        return None
    of_status = [c for c in await list_columns(session, project_id) if c.status == status]
    for column in of_status:
        if column.name_key == name_key(name):
            return column.id
    known = ", ".join(c.name for c in of_status) or "none"
    raise ServiceError(f'No column "{name}" in {status} (its columns: {known})')


async def check_for(session: AsyncSession, project_id: int, status: str, column_id: int) -> None:
    column = await get(session, project_id, column_id)
    if column.status != status:
        raise ServiceError(f'Column "{column.name}" belongs to {column.status}, not {status}')


def label(status: str, column: str | None) -> str:
    """How agents see where a ticket is: in_progress/Testing."""
    return f"{status}/{column}" if column else status


def briefing_line(columns: list[BoardColumn]) -> str:
    """One line for the manager's briefing; "" without columns."""
    if not columns:
        return ""
    by_status: dict[str, list[str]] = {}
    for column in columns:
        by_status.setdefault(column.status, []).append(column.name)
    parts = "; ".join(f"{status}: {', '.join(names_)}" for status, names_ in by_status.items())
    return (
        f"Board columns inside the statuses ({parts}). They only sort tickets of their status (update_task column); "
        "a status change takes a ticket out of its column. Changes to them: propose_board_columns, never otherwise."
    )


# --- proposals (the manager's propose_board_columns, carried out by the user's "Apply")


async def validate_changes(session: AsyncSession, project_id: int, changes: list[dict[str, Any]]) -> None:
    """Fails with what is wrong, before anything is proposed or applied (on a copy of the columns)."""
    columns = {c.name_key: c.status for c in await list_columns(session, project_id)}
    for change in changes:
        action, name = change.get("action"), _clean(change.get("name", ""))
        if action == "add":
            _status(change.get("status", ""))
            if name_key(name) in columns:
                raise ServiceError(f'There is a column "{name}" already')
            columns[name_key(name)] = change["status"]
        elif action in ("rename", "remove"):
            if name_key(name) not in columns:
                raise ServiceError(f'No column "{name}"')
            status = columns.pop(name_key(name))
            if action == "rename":
                new = _clean(change.get("new_name", ""))
                if name_key(new) in columns:
                    raise ServiceError(f'There is a column "{new}" already')
                columns[name_key(new)] = status
        else:
            raise ServiceError(f"Unknown change: {action}")


def change_text(change: dict[str, Any]) -> str:
    if change["action"] == "add":
        text = f'Add "{change["name"]}" under {change["status"]}'
    elif change["action"] == "rename":
        text = f'Rename "{change["name"]}" to "{change["new_name"]}"'
    else:
        text = f'Remove "{change["name"]}" (its tickets go back to the plain part of their status)'
    return text + (f" — {change['reason']}" if change.get("reason") else "")


async def apply_changes(session: AsyncSession, project_id: int, changes: list[dict[str, Any]]) -> list[int]:
    """Carries out an accepted proposal, without committing. Returns the tickets whose column went."""
    await validate_changes(session, project_id, changes)
    moved: list[int] = []
    for change in changes:
        by_name = {c.name_key: c for c in await list_columns(session, project_id)}
        if change["action"] == "add":
            await create(session, project_id, change["status"], change["name"], commit=False)
        elif change["action"] == "rename":
            await rename(session, by_name[name_key(_clean(change["name"]))], change["new_name"], commit=False)
        else:
            moved += await delete(session, by_name[name_key(_clean(change["name"]))], commit=False)
    return moved
