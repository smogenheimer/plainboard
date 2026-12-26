"""Ticket tools. Status changes are reserved for the manager (it owns ticket flow)."""

from __future__ import annotations

from typing import Literal

from sqlalchemy import func, select
from pydantic import BaseModel, Field

from ..models import Assignment, Task, TaskStatus
from ..schemas import CUSTOMER_DESCRIPTION_MAX, CUSTOMER_TITLE_MAX, TEST_STEPS_MAX, USER_ACTION_MAX, CustomerTextIn, DecisionOption, LanguageCode, LabelColor, Priority, Status, TaskCreate, TaskUpdate
from ..services import agents as agent_service
from ..services import board as board_service
from ..services import columns as column_service
from ..services import decisions as decision_service
from ..services import epics as epic_service
from ..services import projects as project_service
from ..services.timing import duration
from .registry import ALL, MANAGER, ToolContext, ToolError, local_tool, tool


EPIC = "Epic by reference (E1) or title"


class ListTasksArgs(BaseModel):
    status: Status | None = None
    priority: Priority | None = None
    label: str | None = None
    epic: str | None = Field(default=None, description=EPIC)
    query: str | None = Field(default=None, description="Text search in title/description")
    archived: bool = Field(default=False, description="true = only archived tickets (off the board)")
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class GetTaskArgs(BaseModel):
    number: int | None = None
    numbers: list[int] = Field(default_factory=list, max_length=10)
    include: list[Literal["get_board_summary", "list_assignments", "list_agents", "list_jobs", "list_notes"]] = Field(default_factory=list)


PROOF = "The member attaches a before and an after picture"
TEST_STEPS = "Markdown list: how to test it, from the design or acceptance criteria"
PREFERRED = "Manager: member it should go to when it starts (a wish)"
CUSTOMER_TEXTS = "The other customer languages: code -> {title, description}; customer_title/description are the default language's"


class CreateTaskArgs(BaseModel):
    title: str
    description: str = ""
    customer_title: str = Field(default="", max_length=CUSTOMER_TITLE_MAX, description="Public, for end users: says clearly what this is, simple words; empty = hidden")
    customer_description: str = Field(default="", max_length=CUSTOMER_DESCRIPTION_MAX, description="Public, for end users: 1-2 short sentences on what they get")
    customer_texts: dict[LanguageCode, CustomerTextIn] = Field(default_factory=dict, description=CUSTOMER_TEXTS)
    status: Status = "backlog"
    priority: Priority = "medium"
    labels: list[str] = Field(default_factory=list)
    needs_visual_proof: bool = Field(default=False, description=PROOF)
    test_steps: str = Field(default="", max_length=TEST_STEPS_MAX, description=TEST_STEPS)
    preferred_agent: str = Field(default="", description=PREFERRED)
    epic: str = Field(default="", description="Manager: " + EPIC)


class CreateTasksArgs(BaseModel):
    tickets: list[CreateTaskArgs] = Field(min_length=1, max_length=50)


class TicketNumbers(BaseModel):
    numbers: list[int] = Field(min_length=1, max_length=200, description="Ticket numbers")


class UpdateTaskArgs(BaseModel, extra="forbid"):
    number: int
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = None
    customer_title: str | None = Field(default=None, max_length=CUSTOMER_TITLE_MAX, description="Public, for end users: says clearly what this is, simple words; empty = hidden")
    customer_description: str | None = Field(default=None, max_length=CUSTOMER_DESCRIPTION_MAX, description="Public, for end users: 1-2 short sentences on what they get")
    customer_texts: dict[LanguageCode, CustomerTextIn] | None = Field(default=None, description=CUSTOMER_TEXTS)
    status: Status | None = None
    priority: Priority | None = None
    labels: list[str] | None = None
    user_action: str | None = Field(default=None, max_length=USER_ACTION_MAX, description="What only the user can do (e.g. test on a phone); highlights the ticket until done; empty = clear")
    column: str | None = Field(default=None, description="Custom board column of its (new) status by name; empty = the status's plain part")
    needs_visual_proof: bool | None = Field(default=None, description=PROOF)
    test_steps: str | None = Field(default=None, max_length=TEST_STEPS_MAX, description=TEST_STEPS)
    preferred_agent: str | None = Field(default=None, description="Member it should go to when it starts (a wish); empty = none")
    epic: str | None = Field(default=None, description=EPIC + "; empty = none")
    archived: bool | None = None


class UpdateTasksArgs(BaseModel, extra="forbid"):
    numbers: list[int] = Field(default_factory=list, max_length=200)
    changes: list[UpdateTaskArgs] = Field(default_factory=list, max_length=50)
    status: Status | None = None
    priority: Priority | None = None
    add_labels: list[str] = Field(default_factory=list)
    remove_labels: list[str] = Field(default_factory=list)
    archived: bool | None = Field(default=None, description="true = take off the board, false = restore")
    epic: str | None = Field(default=None, description=EPIC + "; empty = none")


class SetTestStepsArgs(BaseModel):
    number: int
    test_steps: str = Field(max_length=TEST_STEPS_MAX, description=TEST_STEPS)


class SortTicketsArgs(BaseModel):
    status: Status
    numbers: list[int] = Field(min_length=1, description="Ticket numbers, top first; other tickets of the column follow below")


class ColorLabelArgs(BaseModel):
    label: str
    color: LabelColor | None = Field(default=None, description="Empty = default color")


class CommentArgs(BaseModel):
    number: int
    body: str = Field(description="Markdown")


class GetCommentsArgs(BaseModel):
    number: int
    offset: int = Field(default=0, ge=0, description="Skip this many newest comments (get_task shows the newest 10)")
    limit: int = Field(default=10, ge=1, le=50)


class AttachFileArgs(BaseModel):
    task_number: int
    path: str = Field(description="File path, absolute or relative to your workspace")
    replaces: int | None = Field(default=None, description="Attachment id this is a new version of; default: the ticket's current file of the same name")


class RequestDecisionArgs(BaseModel):
    task_number: int
    kind: Literal["decision", "review", "action"] = Field(
        default="decision", description="decision: choose or answer. review: look at a result, approve or ask for changes. action: something only the user can do, then done"
    )
    question: str = Field(description="One short question (for an action: what to do) in plain words, no jargon")
    details: str = Field(default="", description="Markdown: background the user needs")
    options: list[DecisionOption] = Field(default_factory=list, max_length=8, description="Choices to click; empty = free answer only")
    attachment_ids: list[int] = Field(default_factory=list, description="Files for the question as a whole")
    no_evidence_reason: str = Field(default="", max_length=300, description="Only if no screenshot, file or link can show it: why (the user sees this)")
    announce: bool = Field(default=False, description="Only announce what you will need later; not the user's turn yet")
    announced_id: int | None = Field(default=None, description="Ask this announced request now")
    optional: bool = Field(default=False, description="The team goes on without waiting; if the user doesn't choose, you decide")
    recommended: int | None = Field(default=None, ge=1, description="Optional ones: number of the option you would choose")
    decide_in_minutes: int | None = Field(default=None, ge=5, le=7 * 24 * 60, description="Optional ones: you are woken then to decide; empty = when the team rests")


class ResolveDecisionArgs(BaseModel):
    decision_id: int
    option: int | None = Field(default=None, ge=1, description="Number of the chosen option")
    note: str = Field(default="", description="The user's answer in their words, or your reason")
    decided_myself: bool = Field(default=False, description="You decided, not the user: only optional ones, reason in note")
    withdraw: bool = Field(default=False, description="The question is no longer needed")
    attachment_ids: list[int] = Field(default_factory=list, description="Attachment version IDs the user was shown")


def ticket_line(task: Task, action: str = "", columns: dict[int, str] | None = None, names: dict[int, str] | None = None, epics: dict[int, str] | None = None) -> str:
    """``action``: what the user has to do for it (board.open_actions). ``columns``: the project's custom column names (#26).
    ``names``: agent names, for its preferred member (#30). ``epics``: epic references (#47)."""
    labels = f" {{{', '.join(task.labels)}}}" if task.labels else ""
    waiting = f" (user to do: {action})" if action else ""
    where = column_service.label(task.status, (columns or {}).get(task.column_id) if task.column_id else None)
    preferred = f" (preferred: {(names or {}).get(task.preferred_agent_id, '?')})" if task.preferred_agent_id else ""
    epic = f" <{(epics or {}).get(task.epic_id, '?')}>" if task.epic_id else ""
    return f"#{task.number} [{where}{', archived' if task.archived_at else ''}] ({task.priority}) {task.title}{epic}{labels}{preferred}{waiting}"


async def preferred_id(ctx: ToolContext, ref: str) -> int | None:
    """A tool's preferred member by slug, name or id; empty = none. Only the manager names one: it hands the work out."""
    if not ref.strip():
        return None
    if not ctx.agent.is_manager:
        raise ToolError("Only the manager names a ticket's preferred member.")
    return (await agent_service.resolve(ctx.session, ctx.project.id, ref)).id


def skip_asked(tasks: list[Task], asked: dict[int, int]) -> str:
    """What an agent learns when its user_action was left out: the open question is on the user's list already."""
    skipped = [f"#{t.number} (decision {asked[t.id]})" for t in tasks if t.id in asked]
    return f" user_action not set for {', '.join(skipped)}: the open decision is on the user's list already." if skipped else ""


async def keep_worked_on(ctx: ToolContext, tasks: list[Task], changes: dict[int, dict]) -> str:
    """Drops a move back to backlog or todo for a ticket an assignment is working on: PlainBoard moved it to
    in progress at the start, and a manager who saw it queued would undo that (#268)."""
    back = [t for t in tasks if changes[t.number].get("status") in (TaskStatus.BACKLOG, TaskStatus.TODO)]
    kept = [t for t in back if t.id in await board_service.worked_on(ctx.session, [t.id for t in back])]
    for task in kept:
        changes[task.number].pop("status")
    return "".join(f" #{t.number} stays {t.status.replace('_', ' ')}: an assignment is working on it." for t in kept)


REVIEW_HINT = " Review is only for what the user has to look at: set user_action with what to check, or move it to done."


def numbers_text(tasks: list[Task]) -> str:
    return ", ".join(f"#{t.number}" for t in tasks)


@tool("list_tasks", "List tickets on the board (compact). Filter by status, priority, label or text.", ListTasksArgs)
async def list_tasks(ctx: ToolContext, args: ListTasksArgs) -> str:
    epic_id = await epic_service.resolve(ctx.session, ctx.project.id, args.epic) if args.epic else None
    tasks = await board_service.list_tasks(
        ctx.session, ctx.project.id, status=args.status, priority=args.priority, label=args.label, query=args.query, archived=args.archived, epic_id=epic_id
    )
    page = tasks[args.offset : args.offset + args.limit]
    if not page:
        return f"No tickets at offset {args.offset} ({len(tasks)} match)." if tasks else "No tickets."
    actions = await board_service.open_actions(ctx.session, [t.id for t in page])
    columns = await column_service.names(ctx.session, ctx.project.id)
    names = await board_service.agent_names(ctx.session, ctx.project.id)
    epics = await epic_service.refs(ctx.session, ctx.project.id)
    text = "\n".join(ticket_line(t, actions.get(t.id, ""), columns, names, epics) for t in page)
    if len(page) < len(tasks):
        text += f"\n(showing {args.offset + 1}-{args.offset + len(page)} of {len(tasks)})"
    return text


@tool("get_board_summary", "Ticket counts per status plus all open tickets.")
async def get_board_summary(ctx: ToolContext, _args) -> str:
    on_board = select(Task.status, func.count()).where(Task.project_id == ctx.project.id, Task.archived_at.is_(None)).group_by(Task.status)
    counts = ", ".join(f"{status}: {n}" for status, n in (await ctx.session.execute(on_board)).all()) or "empty board"
    archived = await ctx.session.scalar(select(func.count()).select_from(Task).where(Task.project_id == ctx.project.id, Task.archived_at.is_not(None)))
    counts += f", archived: {archived}" if archived else ""
    open_tasks = [t for t in await board_service.list_tasks(ctx.session, ctx.project.id) if t.status != "done"]
    colors = ", ".join(f"{label}={color}" for label, color in ctx.project.label_colors.items())
    more = f"\n(+{len(open_tasks) - 40} more open: list_tasks)" if len(open_tasks) > 40 else ""
    actions = await board_service.open_actions(ctx.session, [t.id for t in open_tasks[:40]])
    columns = await column_service.list_columns(ctx.session, ctx.project.id)
    names = {c.id: c.name for c in columns}
    if columns:
        per_column = select(Task.column_id, func.count()).where(Task.project_id == ctx.project.id, Task.archived_at.is_(None), Task.column_id.is_not(None)).group_by(Task.column_id)
        in_column = dict((await ctx.session.execute(per_column)).all())
        counts += "\nColumns: " + ", ".join(f"{column_service.label(c.status, c.name)}: {in_column.get(c.id, 0)}" for c in columns)
    agents = await board_service.agent_names(ctx.session, ctx.project.id)
    epics = await epic_service.refs(ctx.session, ctx.project.id)
    open_epics = await epic_service.on_board(ctx.session, ctx.project.id)
    return (
        f"Counts: {counts}\n"
        + (f"Label colors: {colors}\n" if colors else "")
        + ("Open epics: " + "; ".join(open_epics) + "\n" if open_epics else "")
        + "\n".join(ticket_line(t, actions.get(t.id, ""), names, agents, epics) for t in open_tasks[:40])
        + more
    )


@tool("get_task", "Full ticket(s) by number or numbers, including files, last 10 comments and recent reports. Bundle other reads with include.", GetTaskArgs)
async def get_task(ctx: ToolContext, args: GetTaskArgs) -> str:
    if args.number is not None and args.numbers:
        raise ToolError("Use number or numbers, not both.")
    numbers = list(dict.fromkeys(args.numbers)) if args.number is None else [args.number]
    if not numbers and not args.include:
        raise ToolError("Give number, numbers or include.")
    parts = []
    succeeded = False
    for name in dict.fromkeys(args.include):
        result = await ctx.runs.execute_tool(ctx.run, name, {})
        succeeded |= not result.is_error
        parts.append(f"{name}: {'Error: ' if result.is_error else ''}{result.text}")
    if numbers:
        tasks = await board_service.tasks_by_number(ctx.session, ctx.project.id, numbers)
        names = await board_service.agent_names(ctx.session, ctx.project.id) if tasks else {}
        for number in numbers:
            if number in tasks:
                parts.append(await board_service.ticket_text(ctx.session, tasks[number], comment_limit=10, names=names))
            else:
                parts.append(f"Ticket #{number} not found")
        succeeded |= bool(tasks)
    if not succeeded:
        raise ToolError("\n".join(parts))
    return "\n\n".join(parts)


@tool("get_comments", "Older ticket comments, page by page (newest first by offset).", GetCommentsArgs)
async def get_comments(ctx: ToolContext, args: GetCommentsArgs) -> str:
    from ..orchestration.prompts import comment_lines

    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.number)
    total = await board_service.count_comments(ctx.session, task.id)
    comments = await board_service.recent_comments(ctx.session, task.id, args.limit, offset=args.offset)
    if not comments:
        return f"No comments at offset {args.offset} ({total} total)."
    names = await board_service.agent_names(ctx.session, ctx.project.id)
    first = total - args.offset - len(comments) + 1
    head = f"Comments {first}-{first + len(comments) - 1} of {total} (oldest first)" + (f"; {first - 1} older: offset={args.offset + len(comments)}" if first > 1 else "")
    return head + ":\n" + "\n".join(comment_lines(comments, names, 2000))


@tool("create_tasks", "Create one or more tickets (e.g. follow-ups you discovered). They land in backlog unless status given.", CreateTasksArgs)
async def create_tasks(ctx: ToolContext, args: CreateTasksArgs) -> str:
    if not ctx.agent.is_manager and any(t.needs_visual_proof for t in args.tickets):
        raise ToolError("Only the manager or the user turns on needs_visual_proof.")
    if not ctx.agent.is_manager and any(t.epic.strip() for t in args.tickets):
        raise ToolError("Only the manager puts tickets into an epic.")
    items = [
        TaskCreate(
            **t.model_dump(exclude={"preferred_agent", "epic"}),
            preferred_agent_id=await preferred_id(ctx, t.preferred_agent),
            epic_id=await epic_service.resolve(ctx.session, ctx.project.id, t.epic),
        )
        for t in args.tickets
    ]
    tasks = await board_service.create_tasks(ctx.session, ctx.project.id, items, by_agent_id=ctx.agent.id)
    return f"Created {numbers_text(tasks)}."


async def _edit_fields(ctx: ToolContext, args: UpdateTaskArgs, task: Task | None = None) -> dict:
    """TaskUpdate fields of one edit; member, epic and custom column (fork) resolved by name."""
    fields = args.model_dump(exclude_none=True, exclude={"number", "column", "preferred_agent", "epic"})
    if args.preferred_agent is not None:
        fields["preferred_agent_id"] = await preferred_id(ctx, args.preferred_agent)
    if args.epic is not None:
        fields["epic_id"] = await epic_service.resolve(ctx.session, ctx.project.id, args.epic)
    if args.column is not None:
        if task is None and not args.status:
            task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.number)
        fields["column_id"] = await column_service.resolve(ctx.session, ctx.project.id, args.status or task.status, args.column)  # type: ignore[union-attr]
    return fields


@tool("update_task", "Edit one ticket. For several use update_tasks.", UpdateTaskArgs, roles=(MANAGER,))
async def update_task(ctx: ToolContext, args: UpdateTaskArgs) -> str:
    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.number)
    fields = await _edit_fields(ctx, args, task)
    # Asking twice: a user_action while a decision is open would wait for a second click (#249).
    asked = await board_service.asked(ctx.session, [task.id]) if fields.get("user_action") else {}
    if asked:
        fields.pop("user_action")
    skipped = skip_asked([task], asked) + await keep_worked_on(ctx, [task], {task.number: fields})
    if not fields:
        return skipped.strip()
    task, _ = await board_service.update_task(ctx.session, task, TaskUpdate(**fields), agent_id=ctx.agent.id)
    unmarked = args.status == "review" and task in await board_service.unmarked_in_review(ctx.session, ctx.project.id)
    action = (await board_service.open_actions(ctx.session, [task.id])).get(task.id, "")
    columns = await column_service.names(ctx.session, ctx.project.id)
    names, epics = await board_service.agent_names(ctx.session, ctx.project.id), await epic_service.refs(ctx.session, ctx.project.id)
    return f"Updated: {ticket_line(task, action, columns, names, epics)}" + (REVIEW_HINT if unmarked else "") + skipped


@tool("set_test_steps", "Write a ticket's test steps (the Tester follows them).", SetTestStepsArgs)
async def set_test_steps(ctx: ToolContext, args: SetTestStepsArgs) -> str:
    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.number)
    await board_service.update_task(ctx.session, task, TaskUpdate(test_steps=args.test_steps), agent_id=ctx.agent.id)
    return f"Test steps of #{task.number} saved."


@tool("update_tasks", "Use numbers for one shared change, or changes for different edits (one per ticket).", UpdateTasksArgs, roles=(MANAGER,))
async def update_tasks(ctx: ToolContext, args: UpdateTasksArgs) -> str:
    fields = args.model_dump(exclude_none=True, exclude={"numbers", "changes", "add_labels", "remove_labels", "epic"})
    if args.epic is not None:
        fields["epic_id"] = await epic_service.resolve(ctx.session, ctx.project.id, args.epic)
    changes: dict[int, TaskUpdate] = {}
    if args.changes:
        if args.numbers or fields or args.add_labels or args.remove_labels:
            raise ToolError("Use changes alone, without numbers or shared fields.")
        for edit in args.changes:
            if edit.number in changes:
                raise ToolError(f"Combine changes for #{edit.number} in one entry.")
            data = await _edit_fields(ctx, edit)
            if not data:
                raise ToolError(f"Nothing to change for #{edit.number}.")
            changes[edit.number] = TaskUpdate(**data)
    else:
        if not args.numbers or not (fields or args.add_labels or args.remove_labels):
            raise ToolError("Nothing to change.")
        changes = dict.fromkeys(args.numbers, TaskUpdate(**fields))
    found = await board_service.tasks_by_number(ctx.session, ctx.project.id, [n for n, change in changes.items() if change.user_action])
    asked = await board_service.asked(ctx.session, [t.id for t in found.values()])
    skipped = skip_asked(list(found.values()), asked)
    for task in found.values():
        if task.id in asked:
            rest = {k: v for k, v in changes[task.number].model_dump(exclude_unset=True).items() if k != "user_action"}
            if rest or args.add_labels or args.remove_labels:
                changes[task.number] = TaskUpdate(**rest)
            else:
                del changes[task.number]
    moving_back = [n for n, change in changes.items() if change.status in (TaskStatus.BACKLOG, TaskStatus.TODO)]
    if moving_back:
        back = list((await board_service.tasks_by_number(ctx.session, ctx.project.id, moving_back)).values())
        data = {t.number: changes[t.number].model_dump(exclude_unset=True) for t in back}
        skipped += await keep_worked_on(ctx, back, data)
        for number, rest in data.items():
            if rest or args.add_labels or args.remove_labels:
                changes[number] = TaskUpdate(**rest)
            else:
                del changes[number]
    tasks, missing = await board_service.update_tasks(
        ctx.session, ctx.project.id, changes, add_labels=args.add_labels, remove_labels=args.remove_labels, agent_id=ctx.agent.id
    )
    text = f"Updated {numbers_text(tasks)}." if tasks else "Nothing updated."
    if args.changes and tasks:
        text = "\n".join(f"Updated: {ticket_line(t)}" for t in tasks)
    text += skipped
    review = [t for t in tasks if changes[t.number].status == "review"]
    if review:
        unmarked = await board_service.unmarked_in_review(ctx.session, ctx.project.id)
        if needs_action := [t for t in review if t in unmarked]:
            text += f"\n{numbers_text(needs_action)}:" + REVIEW_HINT
    return text + (f" Not found: {', '.join(f'#{n}' for n in missing)}." if missing else "")


@tool("sort_tickets", "Set the order of tickets within a board column.", SortTicketsArgs, roles=(MANAGER,))
async def sort_tickets(ctx: ToolContext, args: SortTicketsArgs) -> str:
    await board_service.sort_column(ctx.session, ctx.project.id, args.status, args.numbers)
    return f"Sorted {args.status}."


@tool("color_label", "Give a label one color across the board.", ColorLabelArgs, roles=(MANAGER,))
async def color_label(ctx: ToolContext, args: ColorLabelArgs) -> str:
    await project_service.set_label_color(ctx.session, ctx.project, args.label, args.color)
    return f"Label {args.label}: {args.color or 'default'}."


@tool("delete_tasks", "Delete tickets permanently.", TicketNumbers, roles=(MANAGER,))
async def delete_tasks(ctx: ToolContext, args: TicketNumbers) -> str:
    tasks = await board_service.get_tasks_by_number(ctx.session, ctx.project.id, args.numbers)
    text = numbers_text(tasks)
    await board_service.delete_tasks(ctx.session, tasks)
    return f"Deleted {text}."


@tool("add_comment", "Comment on a ticket: what the user must know and no report says.", CommentArgs, roles=ALL)
async def add_comment(ctx: ToolContext, args: CommentArgs) -> str:
    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.number)
    # The report of an assignment stays with its ticket: a comment next to it says the same thing twice.
    assignment = await ctx.session.get(Assignment, ctx.run.assignment_id) if ctx.run.assignment_id else None
    if assignment and assignment.task_id == task.id:
        raise ToolError(f"Not added: ticket #{args.number} shows the report of your assignment, so say it there, once.")
    comment = await board_service.add_comment(ctx.session, task, args.body, author_kind="agent", agent_id=ctx.agent.id)
    await ctx.runs.comment_added(ctx.session, task, comment)
    return f"Commented on #{args.number}."


class SendFilesArgs(BaseModel):
    paths: list[str] = Field(default_factory=list, description="Files in your workspace (absolute or relative)")
    attachment_ids: list[int] = Field(default_factory=list, description="Existing attachments, e.g. from a ticket")


local_tool("send_files", "Show files to the user in your chat; images appear inline.", SendFilesArgs)
local_tool("attach_file", "Attach a file from your workspace to a ticket (e.g. screenshot, report).", AttachFileArgs)


class WorkspaceSnapshotsArgs(BaseModel):
    repo: str = Field(default="", description="Repository folder; empty = all")
    restore: str = Field(default="", description="Snapshot id to restore; empty = list")
    mode: Literal["branch", "stash"] = Field(default="branch", description="Restore into a new branch or as a stash entry")
    branch: str = Field(default="", description="Name of the new branch")


local_tool(
    "workspace_snapshots",
    "Automatic snapshots of uncommitted work in your repositories (each turn, 7 days): list, or restore one into a new branch or a stash. Never touches the working tree.",
    WorkspaceSnapshotsArgs,
)


@tool("request_decision", "Ask the user to decide on a ticket; this marks the ticket on the board. Show what it is about (attachment_ids or a link). Their answer arrives as an update.", RequestDecisionArgs, roles=(MANAGER,))
async def request_decision(ctx: ToolContext, args: RequestDecisionArgs) -> str:
    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.task_number)
    decision = await decision_service.create(
        ctx.session, task, args.question, kind=args.kind, details=args.details, options=args.options, attachment_ids=args.attachment_ids, agent_id=ctx.agent.id,
        evidence=True, no_evidence_reason=args.no_evidence_reason, announce=args.announce, announced_id=args.announced_id,
        optional=args.optional, recommended=args.recommended - 1 if args.recommended else None, decide_in_minutes=args.decide_in_minutes,
    )  # fmt: skip
    if args.announce:
        return f"Announced {args.kind} {decision.id} on ticket #{task.number}; ask it with announced_id={decision.id} when it is due."
    if decision.optional:
        when = f"in {duration(args.decide_in_minutes * 60)}" if args.decide_in_minutes else "when the team rests"
        return f"Optional decision {decision.id} is on the user's list for ticket #{task.number}. Go on with all that doesn't depend on it. Still open {when}, you are asked to decide."
    text = f"{args.kind.capitalize()} {decision.id} is waiting for the user on ticket #{task.number}."
    if args.kind == "action":
        return text
    text = text[:-1] + "; it is on their list, no user_action needed."
    if action := (await board_service.open_actions(ctx.session, [task.id])).get(task.id):
        text += f" #{task.number} also has user to do: {action!r}. If that only asks for this decision, clear it (update_task user_action \"\")."
    return text


@tool("resolve_decision", "Record the answer the user gave you directly, decide an optional one yourself, or withdraw the question.", ResolveDecisionArgs, roles=(MANAGER,))
async def resolve_decision(ctx: ToolContext, args: ResolveDecisionArgs) -> str:
    decision = await decision_service.get_in_project(ctx.session, ctx.project.id, args.decision_id)
    if args.withdraw and args.decided_myself:
        raise ToolError("Either withdraw it or decide it.")
    if args.withdraw:
        await decision_service.withdraw(ctx.session, decision)
        return f"Withdrew decision {decision.id}."
    option_index = args.option - 1 if args.option else None
    if decision.column_changes:
        raise ToolError("Only the user can apply or decline a board column proposal, on the board. You can withdraw it.")
    await decision_service.answer(ctx.session, decision, option_index=option_index, text=args.note, by="manager" if args.decided_myself else "agent", agent_id=ctx.agent.id, attachment_ids=args.attachment_ids)
    if decision.requested_by_agent_id not in (None, ctx.agent.id):  # e.g. a doc agent's proposal (#156)
        await ctx.runs.decision_answered(ctx.session, decision)
    return f"Recorded decision {decision.id}."


class ColumnChange(BaseModel):
    action: Literal["add", "rename", "remove"]
    name: str = Field(min_length=1, max_length=60, description="The column (for add: the new one)")
    status: Status | None = Field(default=None, description="add: the status it goes into")
    new_name: str = Field(default="", max_length=60, description="rename: its new name")
    reason: str = Field(default="", max_length=300)


class ProposeColumnsArgs(BaseModel):
    task_number: int = Field(description="The ticket the proposal belongs to (e.g. the one that shows the need)")
    changes: list[ColumnChange] = Field(min_length=1, max_length=20)
    reason: str = Field(description="Why, in plain words, for the user")


@tool(
    "propose_board_columns",
    "Propose custom board columns inside the statuses (add/rename/remove). The user applies or declines it with one click; you never change columns yourself.",
    ProposeColumnsArgs,
    roles=(MANAGER,),
)
async def propose_board_columns(ctx: ToolContext, args: ProposeColumnsArgs) -> str:
    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.task_number)
    changes = [c.model_dump(exclude_defaults=True) | {"action": c.action, "name": c.name} for c in args.changes]
    for change in changes:
        if change["action"] == "add" and not change.get("status"):
            raise ToolError(f'Adding "{change["name"]}" needs its status.')
        if change["action"] == "rename" and not change.get("new_name"):
            raise ToolError(f'Renaming "{change["name"]}" needs new_name.')
    await column_service.validate_changes(ctx.session, ctx.project.id, changes)
    details = args.reason.strip() + "\n\n" + "\n".join(f"- {column_service.change_text(c)}" for c in changes)
    decision = await decision_service.create(
        ctx.session, task, "Change the board columns?", details=details, agent_id=ctx.agent.id, column_changes=changes,
        options=[DecisionOption(label="Apply", description="Change the columns as proposed"), DecisionOption(label="Decline", description="Keep the columns as they are")],
    )
    return f"Proposal {decision.id} is waiting for the user on ticket #{task.number}; their answer arrives as an update."

