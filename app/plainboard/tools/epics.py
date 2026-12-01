"""Epic tools (#47), shaped like the ticket tools. Only the manager changes epics; members see a ticket's epic in get_task and read it with get_epic."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..schemas import EpicCreate, Priority, Status
from ..services import epics as epic_service
from .registry import ALL, MANAGER, ToolContext, ToolError, tool

EPIC = "Epic by reference (E1) or title"


class ListEpicsArgs(BaseModel):
    status: Status | None = None
    priority: Priority | None = None
    query: str | None = Field(default=None, description="Text search in title/description")
    archived: bool = Field(default=False, description="true = only archived epics")
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class EpicRef(BaseModel):
    epic: str = Field(description=EPIC)


class CreateEpicArgs(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", description="Markdown: the goal")
    status: Status = "backlog"
    priority: Priority = "medium"


class CreateEpicsArgs(BaseModel):
    epics: list[CreateEpicArgs] = Field(min_length=1, max_length=50)


class UpdateEpicArgs(EpicRef):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    status: Status | None = None
    priority: Priority | None = None
    archived: bool | None = Field(default=None, description="true = take off the epics table, false = restore")


class EpicRefs(BaseModel):
    epics: list[str] = Field(min_length=1, max_length=200, description="Epics by reference (E1) or title")


class UpdateEpicsArgs(EpicRefs):
    status: Status | None = None
    priority: Priority | None = None
    archived: bool | None = Field(default=None, description="true = take off the epics table, false = restore")


class SortEpicsArgs(EpicRefs):
    epics: list[str] = Field(min_length=1, max_length=200, description="Epics top first; the others follow below")


async def _many(ctx: ToolContext, given: list[str]) -> list:
    found = [await epic_service.find(ctx.session, ctx.project.id, g) for g in given]
    return list({e.id: e for e in found}.values())


def _refs(epics: list) -> str:
    return ", ".join(epic_service.ref(e) for e in epics)


@tool("list_epics", "List epics in their order, with progress. Filter by status, priority or text.", ListEpicsArgs, roles=(MANAGER,))
async def list_epics(ctx: ToolContext, args: ListEpicsArgs) -> str:
    epics = await epic_service.list_epics(ctx.session, ctx.project.id, archived=args.archived, status=args.status, priority=args.priority, query=args.query)
    page = epics[args.offset : args.offset + args.limit]
    if not page:
        return f"No epics at offset {args.offset} ({len(epics)} match)." if epics else "No epics."
    counts = await epic_service.progress(ctx.session, ctx.project.id)
    text = "\n".join(epic_service.line(e, *counts.get(e.id, (0, 0))) for e in page)
    return text + (f"\n(showing {args.offset + 1}-{args.offset + len(page)} of {len(epics)})" if len(page) < len(epics) else "")


@tool("get_epic", "An epic (a larger goal) with its description and its tickets.", EpicRef, roles=ALL)
async def get_epic(ctx: ToolContext, args: EpicRef) -> str:
    return await epic_service.text(ctx.session, await epic_service.find(ctx.session, ctx.project.id, args.epic))


@tool("create_epics", "Create epics: larger goals that hold tickets (put tickets in with epic on create_tasks/update_task).", CreateEpicsArgs, roles=(MANAGER,))
async def create_epics(ctx: ToolContext, args: CreateEpicsArgs) -> str:
    epics = await epic_service.create(ctx.session, ctx.project.id, [EpicCreate(**e.model_dump()) for e in args.epics])
    return f"Created {_refs(epics)}."


@tool("update_epic", "Change an epic's fields or move it to another status.", UpdateEpicArgs, roles=(MANAGER,))
async def update_epic(ctx: ToolContext, args: UpdateEpicArgs) -> str:
    epic = await epic_service.find(ctx.session, ctx.project.id, args.epic)
    epic = await epic_service.update(ctx.session, epic, **args.model_dump(exclude_unset=True, exclude={"epic"}))
    done, total = (await epic_service.progress(ctx.session, ctx.project.id)).get(epic.id, (0, 0))
    return f"Updated: {epic_service.line(epic, done, total)}"


@tool("update_epics", "Apply the same change to many epics at once: move, set priority, archive.", UpdateEpicsArgs, roles=(MANAGER,))
async def update_epics(ctx: ToolContext, args: UpdateEpicsArgs) -> str:
    fields = args.model_dump(exclude_unset=True, exclude={"epics"})
    if not fields:
        raise ToolError("Nothing to change.")
    epics = await epic_service.update_many(ctx.session, await _many(ctx, args.epics), **fields)
    return f"Updated {_refs(epics)}."


@tool("sort_epics", "Set the order of the epics table.", SortEpicsArgs, roles=(MANAGER,))
async def sort_epics(ctx: ToolContext, args: SortEpicsArgs) -> str:
    epics = await _many(ctx, args.epics)
    await epic_service.reorder(ctx.session, ctx.project.id, [e.id for e in epics])
    return f"Sorted: {_refs(epics)} first."


@tool("delete_epics", "Delete epics permanently; their tickets stay, without an epic.", EpicRefs, roles=(MANAGER,))
async def delete_epics(ctx: ToolContext, args: EpicRefs) -> str:
    epics = await _many(ctx, args.epics)
    text = _refs(epics)
    await epic_service.delete(ctx.session, epics)
    return f"Deleted {text}."
