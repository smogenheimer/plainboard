"""The supervisor's tools (#27, #28): read every project, propose changes. Nothing here writes to a project.

Reading reuses the board's own reading tools (``look``): the supervisor calls one of them in another project as
that project's manager would, so there is one implementation of "list the tickets". Every change is a proposal
(``services/supervisor.Proposal``) the user sees with buttons; only a press carries it out.
"""

from __future__ import annotations

import dataclasses
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from ..models import Attachment, DecisionStatus, Project
from ..services import agents as agent_service
from ..services import board as board_service
from ..services import decisions as decision_service
from ..services import supervisor as supervisor_service
from ..services.errors import NotFound
from ..services.util import truncate
from . import registry
from .registry import SUPERVISOR, ToolContext, ToolError, tool

# The board tools ``look`` may call: each of them only reads (the same set a person's question may use).
READS = frozenset(
    {
        "get_board_summary", "list_tasks", "get_task", "get_comments", "list_assignments", "list_runs", "list_jobs", "read_chat",
        "list_agents", "get_agent", "list_notes", "get_note", "list_todos", "list_schedules", "get_project", "list_repositories",
        "search_history", "flow_check", "time_report", "list_ideas", "get_idea", "get_system_status",
    }
)  # fmt: skip
ROLES = (SUPERVISOR,)


@tool("overview", "All projects at a glance: what is paused or broken, what runs, what waits for the user.", roles=ROLES)
async def overview(ctx: ToolContext, _args) -> str:
    return await supervisor_service.overview(ctx.session, ctx.runs.runners)


class RequestsArgs(BaseModel):
    project: str | None = Field(default=None, description="Name; empty: all projects")


@tool("open_requests", "What waits for the user (decisions, reviews, actions), with ids R<n>.", RequestsArgs, roles=ROLES)
async def open_requests(ctx: ToolContext, args: RequestsArgs) -> str:
    project_id = (await supervisor_service.find_project(ctx.session, args.project)).id if args.project else None
    rows = await supervisor_service.open_requests(ctx.session, project_id, limit=40)
    return "\n".join(supervisor_service.request_line(*r) for r in rows) or "Nothing waits for the user."


class RequestArgs(BaseModel):
    id: int = Field(description="The request's number, R<n> without the R")


@tool("get_request", "One request in full: question, details, options.", RequestArgs, roles=ROLES)
async def get_request(ctx: ToolContext, args: RequestArgs) -> str:
    decision = await decision_service.get(ctx.session, args.id)
    project = await ctx.session.get(Project, decision.project_id)
    task = await board_service.get_task(ctx.session, decision.task_id)
    options = "\n".join(f"{i}. {o.get('label', '')}" + (f": {o['description']}" if o.get("description") else "") for i, o in enumerate(decision.options or []))
    ids = list(dict.fromkeys([*decision.attachment_ids, *(a for o in decision.options or [] for a in o.get("attachment_ids", []))]))
    names = dict((await ctx.session.execute(select(Attachment.id, Attachment.filename).where(Attachment.id.in_(ids)))).all()) if ids else {}
    files = ", ".join(f"{i} {names[i]}" for i in ids if i in names)
    return (
        f"R{decision.id} [{decision.kind}, {decision.status}] {project.name if project else ''} #{task.number} {task.title}\n"
        f"{decision.question}\n{truncate(decision.details or '', 3000)}"
        + (f"\nOptions (index):\n{options}" if options else "\nFree answer.")
        + (f"\nFiles (show_files): {files}" if files else "")
    )


class ShowFilesArgs(BaseModel):
    attachment_ids: list[int] = Field(min_length=1, max_length=supervisor_service.SHOW_LIMIT, description="Ids as get_request and get_task list them")


@tool("show_files", "Show attachments with your answer; pictures also go to Telegram.", ShowFilesArgs, roles=ROLES)
async def show_files(ctx: ToolContext, args: ShowFilesArgs) -> str:
    files = await supervisor_service.show_files(ctx.session, args.attachment_ids, run_id=ctx.run.run_id)
    return "Shown: " + ", ".join(f.filename for f in files) + "."


class LookArgs(BaseModel):
    project: str = Field(description="Project name")
    tool: str = Field(description="One of: " + ", ".join(sorted(READS)))
    args: dict = Field(default_factory=dict, description="That tool's arguments")


@tool("look", "Run a reading board tool in a project, as its manager sees it.", LookArgs, roles=ROLES)
async def look(ctx: ToolContext, args: LookArgs) -> str:
    if args.tool not in READS:
        raise ToolError(f"Not a reading tool. One of: {', '.join(sorted(READS))}")
    project = await supervisor_service.find_project(ctx.session, args.project)
    manager = await agent_service.get_manager(ctx.session, project.id)
    run = dataclasses.replace(ctx.run, project_id=project.id, agent_id=manager.id, tools=READS)
    inner = registry.ToolContext(session=ctx.session, project=project, agent=manager, run=run, runs=ctx.runs)
    result = await registry.execute(args.tool, inner, args.args)
    return ("Error: " if result.is_error else "") + result.text


# --- proposals ------------------------------------------------------------------------------------

SHOWN = "P{id} is shown to the user with buttons. Nothing happens until they press yes; you read the outcome with your next turn."


async def _propose(ctx: ToolContext, kind: str, summary: str, data: dict, project_id: int | None) -> str:
    proposal = await supervisor_service.propose(ctx.session, kind, summary, data, project_id=project_id, run_id=ctx.run.run_id)
    return SHOWN.format(id=proposal.id)


class TicketArgs(BaseModel):
    project: str
    title: str = Field(max_length=300)
    description: str = Field(default="", description="Short: what and why, in the user's words")
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    status: Literal["backlog", "todo"] = "backlog"


@tool("propose_ticket", "Propose a new ticket. The user creates, changes or drops it.", TicketArgs, roles=ROLES)
async def propose_ticket(ctx: ToolContext, args: TicketArgs) -> str:
    project = await supervisor_service.find_project(ctx.session, args.project)
    summary = f"New ticket in {project.name} ({args.status}, {args.priority}): {args.title}" + (f"\n{args.description}" if args.description else "")
    return await _propose(ctx, "ticket", summary, args.model_dump(exclude={"project"}), project.id)


class CommentArgs(BaseModel):
    project: str
    number: int = Field(description="Ticket number")
    text: str


@tool("propose_comment", "Propose a comment on a ticket, in the user's name.", CommentArgs, roles=ROLES)
async def propose_comment(ctx: ToolContext, args: CommentArgs) -> str:
    project = await supervisor_service.find_project(ctx.session, args.project)
    task = await board_service.get_task_by_number(ctx.session, project.id, args.number)
    return await _propose(ctx, "comment", f"Comment on {project.name} #{task.number} {task.title}:\n{args.text}", {"number": task.number, "text": args.text}, project.id)


class AnswerArgs(BaseModel):
    id: int = Field(description="The request, R<n> without the R")
    option: int | None = Field(default=None, description="Index of the chosen option")
    text: str = Field(default="", description="Free answer or note")


@tool("propose_answer", "Propose the user's answer to an open request.", AnswerArgs, roles=ROLES)
async def propose_answer(ctx: ToolContext, args: AnswerArgs) -> str:
    decision = await decision_service.get(ctx.session, args.id)
    if decision.status != DecisionStatus.OPEN:
        raise ToolError(f"R{decision.id} is {decision.status}, not open")
    options = decision.options or []
    if args.option is not None and not 0 <= args.option < len(options):
        raise ToolError(f"Option index 0-{len(options) - 1}")
    if args.option is None and not args.text.strip():
        raise ToolError("Give an option or a text")
    chosen = options[args.option].get("label", "") if args.option is not None else ""
    summary = f"Answer R{decision.id} ({truncate(decision.question, 120)}): " + " · ".join(x for x in (chosen, args.text.strip()) if x)
    return await _propose(ctx, "answer", summary, {"request_id": decision.id, "option": args.option, "text": args.text}, decision.project_id)


class MessageArgs(BaseModel):
    project: str
    text: str
    agent: str | None = Field(default=None, description="Agent name; empty: the manager")


@tool("propose_message", "Propose a chat message from the user to a project's manager (or one agent).", MessageArgs, roles=ROLES)
async def propose_message(ctx: ToolContext, args: MessageArgs) -> str:
    project = await supervisor_service.find_project(ctx.session, args.project)
    agents = await agent_service.list_for_project(ctx.session, project.id, doc_agents=False)
    to = next((a for a in agents if a.is_manager), None) if not args.agent else next((a for a in agents if a.name.lower() == args.agent.lower()), None)
    if to is None:
        raise NotFound(f"No agent '{args.agent}' in {project.name}: " + ", ".join(a.name for a in agents))
    return await _propose(ctx, "message", f"Message to {to.name} in {project.name}:\n{args.text}", {"agent_id": to.id, "text": args.text}, project.id)


class PauseArgs(BaseModel):
    project: str | None = Field(default=None, description="Name; empty: everything")
    resume: bool = Field(default=False, description="true: go on again instead")


@tool("propose_pause", "Propose to pause, or resume, one project or everything.", PauseArgs, roles=ROLES)
async def propose_pause(ctx: ToolContext, args: PauseArgs) -> str:
    project = await supervisor_service.find_project(ctx.session, args.project) if args.project else None
    what = project.name if project else "everything"
    kind = "resume" if args.resume else "pause"
    return await _propose(ctx, kind, f"{'Resume' if args.resume else 'Pause'} {what}", {}, project.id if project else None)
