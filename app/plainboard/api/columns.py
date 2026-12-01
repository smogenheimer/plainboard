"""A project's own board columns inside the five statuses (#26): its owners and admins change them (services/access.py)."""

from __future__ import annotations

from fastapi import APIRouter

from ..models import Project
from ..schemas import BoardColumnCreate, BoardColumnOrder, BoardColumnOut, BoardColumnUpdate, Status, StatusNameOut, StatusNameUpdate
from ..services import columns as column_service
from .deps import Session

router = APIRouter(prefix="/api/projects/{project_id}/columns", tags=["board"])


@router.get("", response_model=list[BoardColumnOut])
async def list_columns(project_id: int, session: Session) -> list[BoardColumnOut]:
    return [BoardColumnOut.model_validate(c) for c in await column_service.list_columns(session, project_id)]


@router.post("", response_model=BoardColumnOut, status_code=201)
async def create_column(project_id: int, body: BoardColumnCreate, session: Session) -> BoardColumnOut:
    return BoardColumnOut.model_validate(await column_service.create(session, project_id, body.status, body.name))


@router.put("/order", response_model=list[BoardColumnOut])
async def reorder_columns(project_id: int, body: BoardColumnOrder, session: Session) -> list[BoardColumnOut]:
    return [BoardColumnOut.model_validate(c) for c in await column_service.reorder(session, project_id, body.status, body.ids)]


@router.get("/statuses", response_model=list[StatusNameOut])
async def status_names(project_id: int, session: Session) -> list[StatusNameOut]:
    """The board's names of the five statuses and their plain parts (#51)."""
    return column_service.status_list(await session.get(Project, project_id))


@router.put("/statuses/{status}", response_model=list[StatusNameOut])
async def set_status_name(project_id: int, status: Status, body: StatusNameUpdate, session: Session) -> list[StatusNameOut]:
    await column_service.set_status_name(session, project_id, status, name=body.name, plain_name=body.plain_name)
    return column_service.status_list(await session.get(Project, project_id))


@router.patch("/{column_id}", response_model=BoardColumnOut)
async def rename_column(project_id: int, column_id: int, body: BoardColumnUpdate, session: Session) -> BoardColumnOut:
    column = await column_service.get(session, project_id, column_id)
    return BoardColumnOut.model_validate(await column_service.rename(session, column, body.name))


@router.delete("/{column_id}", status_code=204)
async def delete_column(project_id: int, column_id: int, session: Session) -> None:
    await column_service.delete(session, await column_service.get(session, project_id, column_id))
