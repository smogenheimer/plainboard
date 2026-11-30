"""A project's epics (#47): who may change tickets may change them (services/access.py)."""

from __future__ import annotations

from fastapi import APIRouter

from ..schemas import EpicCreate, EpicOrder, EpicOut, EpicUpdate
from ..services import epics as epic_service
from .deps import Session

router = APIRouter(prefix="/api/projects/{project_id}/epics", tags=["board"])


@router.get("", response_model=list[EpicOut])
async def list_epics(project_id: int, session: Session, archived: bool = False) -> list[EpicOut]:
    return await epic_service.outs(session, project_id, await epic_service.list_epics(session, project_id, archived=archived))


@router.post("", response_model=EpicOut, status_code=201)
async def create_epic(project_id: int, body: EpicCreate, session: Session) -> EpicOut:
    (epic,) = await epic_service.create(session, project_id, [body])
    return (await epic_service.outs(session, project_id, [epic]))[0]


@router.put("/order", response_model=list[EpicOut])
async def order_epics(project_id: int, body: EpicOrder, session: Session) -> list[EpicOut]:
    return await epic_service.outs(session, project_id, await epic_service.reorder(session, project_id, body.ids))


@router.patch("/{epic_id}", response_model=EpicOut)
async def update_epic(project_id: int, epic_id: int, body: EpicUpdate, session: Session) -> EpicOut:
    epic = await epic_service.get(session, project_id, epic_id)
    epic = await epic_service.update(session, epic, **body.model_dump(exclude_unset=True))
    return (await epic_service.outs(session, project_id, [epic]))[0]


@router.delete("/{epic_id}", status_code=204)
async def delete_epic(project_id: int, epic_id: int, session: Session) -> None:
    await epic_service.delete(session, [await epic_service.get(session, project_id, epic_id)])
