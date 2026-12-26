"""Tickets, comments and attachments."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO

from sqlalchemy import delete, event, func, inspect, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, aliased
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..events import bus
from ..models import (
    ACTIVE_RUN_STATUSES,
    Agent,
    Assignment,
    AssignmentStatus,
    Attachment,
    Comment,
    Decision,
    DecisionKind,
    DecisionStatus,
    Idea,
    Job,
    JobStatus,
    Landing,
    LandingStatus,
    Project,
    ProjectRole,
    Repository,
    Run,
    RunStatus,
    Task,
    TaskCommitRef,
    TaskStatus,
    TaskTransition,
    Todo,
    Train,
    TrainStatus,
    User,
    utcnow,
)
from ..schemas import AssignmentOut, AttachmentOut, CommentOut, CommitRefCreate, CommitRefKey, CommitRefOut, DecisionOut, PublicBoard, PublicTask, TaskCreate, TaskDetail, TaskIssue, TaskOut, TaskUpdate
from . import customer_texts, flow_log, ticket_state
from . import epics as epic_service
from . import mentions as mention_service
from . import users as user_service
from .errors import NotFound, ServiceError
from .timing import duration, ticket_times
from .util import truncate

log = logging.getLogger(__name__)

OPEN_ASSIGNMENT_STATUSES = (AssignmentStatus.QUEUED, AssignmentStatus.RUNNING)


async def _next_position(session: AsyncSession, project_id: int, status: str) -> float:
    current = await session.scalar(select(func.max(Task.position)).where(Task.project_id == project_id, Task.status == status))
    return (current or 0.0) + 1024.0


async def create_task(session: AsyncSession, project_id: int, data: TaskCreate, *, by_agent_id: int | None = None) -> Task:
    (task,) = await create_tasks(session, project_id, [data], by_agent_id=by_agent_id)
    return task


async def create_tasks(session: AsyncSession, project_id: int, items: list[TaskCreate], *, by_agent_id: int | None = None) -> list[Task]:
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFound("Project not found")
    tasks = []
    done_in: dict[int, Task] = {}  # epic id → its last ticket created done
    for data in items:
        if data.preferred_agent_id is not None:
            await check_preferred(session, project_id, data.preferred_agent_id)
        if data.epic_id is not None:
            await epic_service.check_for(session, project_id, data.epic_id)
        project.task_counter += 1
        task = Task(
            project_id=project_id,
            number=project.task_counter,
            title=data.title,
            description=data.description,
            customer_title=data.customer_title,
            customer_description=data.customer_description,
            status=data.status,
            priority=data.priority,
            labels=data.labels,
            needs_visual_proof=data.needs_visual_proof,
            test_steps=data.test_steps,
            position=await _next_position(session, project_id, data.status),
            created_by_agent_id=by_agent_id,
            preferred_agent_id=data.preferred_agent_id,
            epic_id=data.epic_id,
            customer_texts={},
        )
        if data.customer_texts:
            customer_texts.apply(task, project, {lang: t.model_dump(exclude_unset=True) for lang, t in data.customer_texts.items()})
        session.add(task)
        session.add(TaskTransition(project_id=project_id, task_number=task.number, from_status=None, status=task.status))
        await session.flush()  # the next ticket's position counts this one
        if task.status == TaskStatus.DONE and task.epic_id:
            done_in[task.epic_id] = task
        tasks.append(task)
    for epic_id in sorted(done_in):  # once per epic, with the whole batch there: a later open ticket counts
        await epic_service.ticket_done(session, done_in[epic_id])
    await session.commit()
    for task in tasks:
        await publish_task(session, task)
    return tasks


async def public_board(session: AsyncSession, project: Project, lang: str | None = None, archived: str = "exclude") -> PublicBoard:
    """What customers may see: only tickets with a customer title in the default language, and nothing
    else about them. Texts in ``lang`` where a ticket has them, else in the default language. ``archived``:
    exclude (the board, as before), include (the board, then the archive, newest first) or only."""
    languages = customer_texts.languages(project)
    tasks = [] if archived == "only" else await list_tasks(session, project.id)
    if archived in ("include", "only"):
        tasks += await list_tasks(session, project.id, archived=True)
    out = []
    for t in tasks:
        if not t.customer_title.strip():
            continue
        served, title, description = customer_texts.served(t, project, lang)
        out.append(PublicTask(number=t.number, lang=served, title=title, description=description, status=t.status, updated_at=t.updated_at, archived_at=t.archived_at))
    return PublicBoard(project=project.name, languages=languages, default_language=languages[0], tasks=out)


async def check_preferred(session: AsyncSession, project_id: int, agent_id: int) -> Agent:
    """A ticket's preferred member (#30): a member of its project's team, not the manager (who hands the work out)."""
    agent = await session.get(Agent, agent_id)
    if agent is None or agent.project_id != project_id or agent.doc_site_id is not None:
        raise ServiceError("The preferred member is not on this project's team")
    if agent.is_manager:
        raise ServiceError("The manager hands the work out: name a team member as preferred")
    return agent


async def update_task(session: AsyncSession, task: Task, data: TaskUpdate, agent_id: int | None = None) -> tuple[Task, str]:
    """Returns the task and its previous status. ``agent_id``: who asks, where the change sets a user action."""
    previous = await _apply_update(session, task, data.model_dump(exclude_unset=True), agent_id)
    await session.commit()
    await publish_task(session, task)
    return task, previous


async def automatic_completion(session: AsyncSession, assignment: Assignment) -> Task | None:
    """A confirmed whole ticket can wait for its one branch, or close if it already landed.
    None means the manager must see it now. Recheck the same conditions at both events."""
    if not assignment.finish_on_landing_at or assignment.status != AssignmentStatus.DONE or not assignment.task_id:
        return None
    task_id = assignment.task_id
    branches = list(await session.scalars(select(Landing).where(Landing.task_id == task_id).limit(2).execution_options(populate_existing=True)))
    if len(branches) != 1:
        return None
    branch = branches[0]
    if branch.assignment_id != assignment.id or branch.agent_id != assignment.agent_id or branch.hold or branch.failures:
        return None
    landed = branch.status == LandingStatus.MERGED
    if landed and branch.train_id:
        train = await session.get(Train, branch.train_id)
        if not train or train.status != TrainStatus.LANDED:
            return None
    elif not landed and branch.status not in (LandingStatus.WAITING, LandingStatus.TRAIN):
        return None

    unchanged = (
        Task.id == task_id, Task.project_id == assignment.project_id, Task.status == TaskStatus.IN_PROGRESS,
        Task.updated_at == assignment.finish_on_landing_at, Task.archived_at.is_(None),  # an open user action is an open decision (fork #17), checked below
        ~select(Assignment.id).where(Assignment.task_id == task_id, Assignment.id != assignment.id).exists(),
        ~select(Run.id).where(Run.task_id == task_id, Run.status.in_(ACTIVE_RUN_STATUSES)).exists(),
        ~select(Job.id).where(Job.assignment_id == assignment.id, Job.status != JobStatus.SUCCEEDED).exists(),
        ~select(Landing.id).where(Landing.task_id == task_id, Landing.id != branch.id).exists(),
        ~select(Landing.id).where(Landing.carried_by == branch.id).exists(),
        ~select(Decision.id).where(Decision.task_id == task_id, Decision.status == DecisionStatus.OPEN).exists(),
        ~select(Comment.id).where(Comment.task_id == task_id, Comment.author_kind != "system", Comment.created_at >= assignment.created_at).exists(),
        ~select(Attachment.id).where(Attachment.task_id == task_id, Attachment.created_at >= assignment.created_at).exists(),
        ~select(Todo.id).where(Todo.agent_id == assignment.agent_id, Todo.done_at.is_(None)).exists(),
    )
    if not landed:
        return await session.scalar(select(Task).where(*unchanged))
    # Claim the unchanged ticket before moving it, including on SQLite where FOR UPDATE has no effect.
    claimed = await session.scalar(update(Task).where(*unchanged).values(updated_at=Task.updated_at).returning(Task).execution_options(populate_existing=True))
    if not claimed:
        return None
    await flow_log.record(session, claimed.project_id, "ticket.completed_on_landing", task_id=task_id, assignment_id=assignment.id, landing_id=branch.id, commit=False)
    await update_task(session, claimed, TaskUpdate(status=TaskStatus.DONE))
    return claimed


async def update_tasks(
    session: AsyncSession,
    project_id: int,
    changes: dict[int, TaskUpdate],
    *,
    add_labels: list[str] | None = None,
    remove_labels: list[str] | None = None,
    agent_id: int | None = None,
) -> tuple[list[Task], list[int]]:
    """Apply one change per ticket in input order, in one transaction."""
    found = await tasks_by_number(session, project_id, list(changes))
    tasks = [found[n] for n in changes if n in found]
    removed = {label.lower() for label in remove_labels or []}
    done_in: dict[int, Task] = {}  # epic id → a ticket of it this change made done
    for task in tasks:
        fields = changes[task.number].model_dump(exclude_unset=True)
        if add_labels or remove_labels:
            labels = [label for label in fields.get("labels", task.labels) if label.lower() not in removed]
            have = {label.lower() for label in labels}
            fields["labels"] = labels + [label for label in add_labels or [] if label.lower() not in have]
        try:
            previous = await _apply_update(session, task, fields, agent_id, check_epic=False)
        except ServiceError as exc:
            raise ServiceError(f"Nothing updated. #{task.number}: {exc}") from exc
        if task.status != previous and task.status == TaskStatus.DONE and task.epic_id:
            done_in[task.epic_id] = task
        await session.flush()  # the next ticket moved into the same column goes below this one
    # Epics locked after all tickets are written and in one order (epics.ticket_done): two batches can't wait on each other.
    for epic_id in sorted(done_in):
        await epic_service.ticket_done(session, done_in[epic_id])
    await session.commit()
    for task in tasks:
        await publish_task(session, task)
    return tasks, [n for n in changes if n not in found]


async def _apply_update(session: AsyncSession, task: Task, fields: dict, agent_id: int | None = None, *, check_epic: bool = True) -> str:
    previous = task.status
    if "user_action" in fields:
        await set_action(session, task, fields.pop("user_action") or "", agent_id)
    if "status" in fields and fields["status"] != previous and "position" not in fields:
        fields["position"] = await _next_position(session, task.project_id, fields["status"])
    archived = fields.pop("archived", None)
    if archived is not None:
        task.archived_at = (task.archived_at or utcnow()) if archived else None
    elif fields.get("status", previous) != previous:
        task.archived_at = None  # moved again: back on the board
    if given := fields.pop("customer_texts", None):
        project = await session.get(Project, task.project_id)
        customer_texts.apply(task, project, given)
    # A custom column (#26) belongs to a status: a status change takes the ticket out of it, unless the same
    # change puts it into a column of its new status.
    if fields.get("preferred_agent_id") is not None:
        await check_preferred(session, task.project_id, fields["preferred_agent_id"])
    if fields.get("epic_id") is not None:
        await epic_service.check_for(session, task.project_id, fields["epic_id"])
    column_given = "column_id" in fields
    column_id = fields.pop("column_id", None)
    if column_id is not None:
        from . import columns as column_service

        await column_service.check_for(session, task.project_id, fields.get("status", task.status), column_id)
    for key, value in fields.items():
        setattr(task, key, value)
    if column_given:
        task.column_id = column_id
    elif task.status != previous:
        task.column_id = None
    if task.status != previous:
        session.add(TaskTransition(project_id=task.project_id, task_number=task.number, from_status=previous, status=task.status))
        if task.status == TaskStatus.DONE and check_epic:
            await epic_service.ticket_done(session, task)
    return previous


async def sort_column(session: AsyncSession, project_id: int, status: str, numbers: list[int]) -> None:
    """Puts the given tickets at the top of a column in this order; the others keep theirs below them."""
    tasks = await list_tasks(session, project_id, status=status)
    by_number = {t.number: t for t in tasks}
    if missing := [n for n in numbers if n not in by_number]:
        raise ServiceError(f"Not in {status}: {', '.join(f'#{n}' for n in missing)}")
    first = list(dict.fromkeys(numbers))
    ordered = [by_number[n] for n in first] + [t for t in tasks if t.number not in first]
    changed = []
    for index, task in enumerate(ordered, 1):
        if task.position != index * 1024.0:
            task.position = index * 1024.0
            changed.append(task)
    await session.commit()
    for task in changed:
        await publish_task(session, task)


async def archive_tasks(session: AsyncSession, project_id: int, *, done_before: datetime | None = None) -> int:
    """Takes done tickets off the board (all, or those finished before a time). Returns how many."""
    q = select(Task).where(Task.project_id == project_id, Task.status == TaskStatus.DONE, Task.archived_at.is_(None))
    if done_before:
        q = q.where(Task.updated_at < done_before)
    tasks = (await session.scalars(q)).all()
    if not tasks:
        return 0
    now = utcnow()
    for task in tasks:
        task.archived_at = now
    await session.commit()
    bus.publish(project_id, "task.archived", {"ids": [t.id for t in tasks]})
    return len(tasks)


async def auto_archive(session: AsyncSession) -> int:
    """Archives done tickets of every project once its auto_archive_days have passed."""
    archived = 0
    for project in (await session.scalars(select(Project).where(Project.auto_archive_days > 0))).all():
        archived += await archive_tasks(session, project.id, done_before=utcnow() - timedelta(days=project.auto_archive_days))
    return archived


async def set_action(session: AsyncSession, task: Task, text: str, agent_id: int | None = None) -> None:
    """What only the user can do for the ticket (#17): an open request of kind action, the ticket's only one.
    Another text replaces it, an empty one withdraws it. Not committed: part of the ticket's update."""
    text = text.strip()
    for open_one in await session.scalars(select(Decision).where(Decision.task_id == task.id, Decision.kind == DecisionKind.ACTION, Decision.status == DecisionStatus.OPEN)):
        if open_one.question == text:
            return
        open_one.status = DecisionStatus.WITHDRAWN
    if text:
        session.add(Decision(project_id=task.project_id, task_id=task.id, kind=DecisionKind.ACTION, question=text, requested_by_agent_id=agent_id, options=[], attachment_ids=[]))


async def open_actions(session: AsyncSession, task_ids: list[int]) -> dict[int, str]:
    """What the user has to do per ticket (its open request of kind action)."""
    if not task_ids:
        return {}
    rows = await session.execute(
        select(Decision.task_id, Decision.question).where(Decision.task_id.in_(task_ids), Decision.kind == DecisionKind.ACTION, Decision.status == DecisionStatus.OPEN).order_by(Decision.id)
    )
    return dict(rows.all())


async def unmarked_in_review(session: AsyncSession, project_id: int) -> list[Task]:
    """Tickets in review that don't say what the user should look at: no open request (an action, a question, a review)."""
    tasks = await list_tasks(session, project_id, status=TaskStatus.REVIEW)
    if not tasks:
        return []
    asked = set(await session.scalars(select(Decision.task_id).where(Decision.project_id == project_id, Decision.status == DecisionStatus.OPEN)))
    return [t for t in tasks if t.id not in asked]


async def asked(session: AsyncSession, task_ids: list[int]) -> dict[int, int]:
    """Tickets with an open question for the user: ticket id -> the first open decision's id. Fork: an open request of
    kind action is the ticket's user_action itself (#17), so it does not count (replacing its text stays possible)."""
    if not task_ids:
        return {}
    rows = await session.execute(
        select(Decision.task_id, Decision.id)
        .where(Decision.task_id.in_(task_ids), Decision.status == DecisionStatus.OPEN, Decision.kind != DecisionKind.ACTION)
        .order_by(Decision.id.desc())
    )
    return dict(rows.all())


async def stale_reviews(session: AsyncSession) -> list[tuple[Project, Agent, list[Task]]]:
    """Tickets that lay in review unchanged for their project's review_days, per project with its manager,
    who decides what happens to them. Each comes once per stale period: again only after another
    review_days. Tickets that wait for the user (user action, open question) or are being worked on stay
    out, as do projects without a manager and paused ones."""
    stale = []
    for project in (await session.scalars(select(Project).where(Project.review_days > 0, Project.paused_at.is_(None)))).all():
        manager = await session.scalar(select(Agent).where(Agent.project_id == project.id, Agent.is_manager.is_(True)))
        if manager is None:
            continue
        now = utcnow()
        cutoff = now - timedelta(days=project.review_days)
        working = set(await session.scalars(select(Run.task_id).where(Run.project_id == project.id, Run.status.in_(ACTIVE_RUN_STATUSES))))
        tasks = [
            t
            for t in await unmarked_in_review(session, project.id)
            if t.updated_at < cutoff and t.id not in working and (t.review_handed_at is None or t.review_handed_at < cutoff)
        ]
        if not tasks:
            continue
        # Handing it over is no change to the ticket: updated_at stays.
        await session.execute(update(Task).where(Task.id.in_([t.id for t in tasks])).values(review_handed_at=now, updated_at=Task.updated_at))
        await session.commit()
        stale.append((project, manager, tasks))
    return stale


async def finish_user_action(
    session: AsyncSession, task: Task, note: str = "", author_name: str | None = None, decision: Decision | None = None,
    *, attachment_ids: list[int] | None = None, shown_only: bool = False, user: User | None = None,
) -> Decision:
    """The user did what the ticket waited for: its open request of kind action (or ``decision``) is answered. Returns it."""
    decision = decision or await session.scalar(
        # Same rule as open_actions: the ticket shows its newest open action, so finishing takes that one.
        select(Decision).where(Decision.task_id == task.id, Decision.kind == DecisionKind.ACTION, Decision.status == DecisionStatus.OPEN).order_by(Decision.id.desc())
    )
    # Taken by whoever closes it: a second click while the first one is on its way tells the manager nothing twice.
    taken = None
    if decision is not None and decision.status == DecisionStatus.OPEN:
        from .decisions import viewed_evidence

        viewed = await viewed_evidence(session, decision, attachment_ids, shown_only=shown_only)
        taken = await session.execute(
            update(Decision)
            .where(Decision.id == decision.id, Decision.status == DecisionStatus.OPEN)
            .values(status=DecisionStatus.ANSWERED, answer_text=note.strip(), answered_by="user", answered_at=utcnow(), attachment_ids=viewed.attachment_ids)
        )
    if taken is None or not taken.rowcount:
        await session.rollback()
        raise ServiceError("This ticket is not waiting for you")
    await session.refresh(decision)
    body = f"Done: {decision.question}" + (f"\n\n{note.strip()}" if note.strip() else "")
    await add_comment(session, task, body, author_name=author_name, by=user)
    return decision


async def delete_task(session: AsyncSession, task: Task) -> None:
    await delete_tasks(session, [task])


async def delete_tasks(session: AsyncSession, tasks: list[Task]) -> None:
    for task in tasks:
        for attachment in (await session.scalars(select(Attachment).where(Attachment.task_id == task.id))).all():
            _remove_file(attachment)
        await session.delete(task)
    deleted = [(t.project_id, t.id) for t in tasks]
    await session.commit()
    for project_id, task_id in deleted:
        bus.publish(project_id, "task.deleted", {"id": task_id})


async def tasks_by_number(session: AsyncSession, project_id: int, numbers: list[int]) -> dict[int, Task]:
    return {t.number: t for t in await session.scalars(select(Task).where(Task.project_id == project_id, Task.number.in_(numbers)))}


async def get_tasks_by_number(session: AsyncSession, project_id: int, numbers: list[int]) -> list[Task]:
    tasks = await tasks_by_number(session, project_id, numbers)
    if missing := [n for n in dict.fromkeys(numbers) if n not in tasks]:
        raise NotFound(f"Not found: {', '.join(f'#{n}' for n in missing)}")
    return [tasks[n] for n in dict.fromkeys(numbers)]


async def get_task(session: AsyncSession, task_id: int) -> Task:
    task = await session.get(Task, task_id)
    if task is None:
        raise NotFound("Ticket not found")
    return task


async def get_task_by_number(session: AsyncSession, project_id: int, number: int) -> Task:
    task = await session.scalar(select(Task).where(Task.project_id == project_id, Task.number == number))
    if task is None:
        raise NotFound(f"Ticket #{number} not found")
    return task


async def idle_in_progress(session: AsyncSession, project_id: int) -> list[Task]:
    """Tickets in progress that nothing is happening on and that aren't waiting for the user."""
    return await untouched(session, project_id, (TaskStatus.IN_PROGRESS,))


async def untouched(session: AsyncSession, project_id: int, statuses: tuple[str, ...]) -> list[Task]:
    """Tickets in these columns that nothing is happening on and that aren't waiting for the user:
    no turn, no open assignment, no branch on its way, no open question (an optional one keeps nobody waiting)."""
    tasks = [t for status in statuses for t in await list_tasks(session, project_id, status=status)]
    if not tasks:
        return []
    busy = {
        *await session.scalars(select(Run.task_id).where(Run.project_id == project_id, Run.status.in_(ACTIVE_RUN_STATUSES))),
        *await session.scalars(select(Decision.task_id).where(Decision.project_id == project_id, Decision.status == DecisionStatus.OPEN, ~Decision.optional)),
        # An assignment stays open while it waits for its jobs, a branch is in flight until it has landed.
        *await session.scalars(select(Assignment.task_id).where(Assignment.project_id == project_id, Assignment.status.in_(OPEN_ASSIGNMENT_STATUSES))),
        *await session.scalars(select(Landing.task_id).where(Landing.project_id == project_id, Landing.status.in_(LANDING_IN_FLIGHT))),
        *(task_id for task_id, _, _ in await carried(session, project_id=project_id)),
    }
    return [t for t in tasks if t.id not in busy]


@dataclass
class Capacity:
    """Use of the parallel agents the user allows. All projects share the limit; managers don't count."""

    limit: int
    busy: int  # members with a turn working or waiting to start (not one that only waits for its own job, in a turn or between turns)
    waiting: list[str]  # this project's members whose turn has not started yet
    idle: list[str]  # this project's members with nothing to do: no turn and no open assignment
    open_work: bool  # tickets to do or in progress (and in the backlog, where the project goes on with it)

    @property
    def working(self) -> int:
        return min(self.busy, self.limit)

    @property
    def free(self) -> int:
        return max(self.limit - self.busy, 0)

    @property
    def over(self) -> int:
        return max(self.busy - self.limit, 0)


async def capacity(
    session: AsyncSession, project_id: int, limit: int, *, except_run_id: int, waiting: set[int] | frozenset[int] = frozenset(), backlog: bool = False
) -> Capacity:
    """The project's own use of its limit; other projects count by themselves.
    ``waiting``: turns that only wait for a job right now (RunManager.waiting_for_job): they take no slot.
    ``backlog``: the project goes on with its Backlog, so tickets there are open work too."""
    members = select(Agent.id).where(~Agent.is_manager)
    top_level = (Run.project_id == project_id, Run.status.in_(ACTIVE_RUN_STATUSES), Run.parent_run_id.is_(None), Run.id != except_run_id, Run.agent_id.in_(members))
    rows = [(a, st, p) for run_id, a, st, p in (await session.execute(select(Run.id, Run.agent_id, Run.status, Run.project_id).where(*top_level))).all() if run_id not in waiting]
    running = {agent_id for agent_id, status, _project in rows if status == RunStatus.RUNNING}
    open_assignment = set(await session.scalars(select(Assignment.agent_id).where(Assignment.status == AssignmentStatus.RUNNING)))
    # A member that waits for its own job takes no slot, and its next assignment waits for that job, not for a slot.
    queued = {agent_id for agent_id, status, _project in rows if status == RunStatus.QUEUED and (agent_id in running or agent_id not in open_assignment)}
    team = list(await session.scalars(select(Agent).where(Agent.project_id == project_id, Agent.enabled, ~Agent.is_manager, Agent.doc_site_id.is_(None)).order_by(Agent.id)))
    active = {agent_id for agent_id, _status, project in rows if project == project_id}
    columns = (TaskStatus.TODO, TaskStatus.IN_PROGRESS, *((TaskStatus.BACKLOG,) if backlog else ()))
    open_tickets = select(Task.id).where(Task.project_id == project_id, Task.archived_at.is_(None), Task.status.in_(columns))
    return Capacity(
        limit=limit,
        busy=len(running | queued),
        waiting=[a.name for a in team if a.id in queued - running],
        idle=[a.name for a in team if a.id not in active and a.id not in open_assignment],
        open_work=bool(await session.scalar(open_tickets.limit(1))),
    )


PREFERRED_LINES = 15


async def preferred_waiting(session: AsyncSession, project_id: int) -> list[str]:
    """Open tickets with a preferred member (#30) and no open work, for the manager's turn: "#12 Backend"."""
    names = await agent_names(session, project_id)
    busy = select(Assignment.task_id).where(Assignment.project_id == project_id, Assignment.status.in_(OPEN_ASSIGNMENT_STATUSES), Assignment.task_id.is_not(None))
    q = select(Task).where(
        Task.project_id == project_id, Task.preferred_agent_id.is_not(None), Task.archived_at.is_(None), Task.status != TaskStatus.DONE, Task.id.not_in(busy)
    )
    tasks = await session.scalars(q.order_by(Task.number).limit(PREFERRED_LINES))
    return [f"#{t.number} {names.get(t.preferred_agent_id, '?')}" for t in tasks]


IN_FLIGHT_LINES = 12
LANDING_IN_FLIGHT = (LandingStatus.WAITING, LandingStatus.TRAIN, LandingStatus.BACK)
LONG_JOB_SECONDS = 2 * 3600  # an assignment waiting this long for one job may be stuck: its agent takes no other work meanwhile


async def in_flight(session: AsyncSession, project_id: int, now: datetime | None = None) -> tuple[list[str], int]:
    """Open assignments and branches on their way to the base branch, one line each, and how many more there are. The
    manager gets this on every turn: what is already ordered comes from here, not from its memory."""
    from . import builds as build_service
    from . import landings as landing_service

    now = now or utcnow()
    names = await agent_names(session, project_id)
    assignments = list(await session.scalars(select(Assignment).where(Assignment.project_id == project_id, Assignment.status.in_(OPEN_ASSIGNMENT_STATUSES)).order_by(Assignment.id)))
    landings = list(await session.scalars(select(Landing).where(Landing.project_id == project_id, Landing.status.in_(LANDING_IN_FLIGHT)).order_by(Landing.id)))
    trains = {t.id: t for t in await session.scalars(select(Train).where(Train.id.in_([x.train_id for x in landings if x.train_id])))} if landings else {}
    task_ids = {x.task_id for x in (*assignments, *landings) if x.task_id}
    numbers = dict((await session.execute(select(Task.id, Task.number).where(Task.id.in_(task_ids)))).all()) if task_ids else {}
    ids = [a.id for a in assignments]
    turns: dict[int, str] = {}
    jobs: dict[int, datetime] = {}
    job_ids: dict[int, list[str]] = {}
    paused = set(await session.scalars(select(Agent.id).where(Agent.project_id == project_id, ~Agent.enabled))) if ids else set()
    if ids:
        for assignment_id, status in (await session.execute(select(Run.assignment_id, Run.status).where(Run.assignment_id.in_(ids), Run.status.in_(ACTIVE_RUN_STATUSES)))).all():
            if status == RunStatus.RUNNING or assignment_id not in turns:
                turns[assignment_id] = status
        started = select(Job.assignment_id, func.min(Job.created_at)).where(Job.assignment_id.in_(ids), Job.status == JobStatus.RUNNING).group_by(Job.assignment_id)
        jobs = dict((await session.execute(started)).all())
        for assignment_id, runner_id in (await session.execute(select(Job.assignment_id, Job.runner_id).where(Job.assignment_id.in_(jobs), Job.status == JobStatus.RUNNING))).all():
            job_ids.setdefault(assignment_id, []).append(runner_id)
    waits = await build_service.waits(session, [*(k for keys in job_ids.values() for k in keys), *(t.job_id for t in trains.values())])

    def age(since: datetime) -> str:
        return duration((now - since).total_seconds())

    lines = []
    for a in assignments:
        if turns.get(a.id) == RunStatus.RUNNING:
            state = "working"
        elif a.agent_id in paused:
            state = "paused with its agent; it goes on by itself when the agent is enabled again"
        elif a.status == AssignmentStatus.QUEUED:
            state = "not started yet"
        elif a.id in jobs and (why := next((waits[k] for k in job_ids[a.id] if k in waits), "")):
            state = f"its build or check has not started ({age(jobs[a.id])}): {why}"
        elif a.id in jobs:
            long = (now - jobs[a.id]).total_seconds() >= LONG_JOB_SECONDS
            state = f"waiting for its own job ({age(jobs[a.id])}" + ("; if it hangs: stop_job)" if long else ")")
        else:
            state = "continues with its next turn"
        ticket = f" for #{numbers[a.task_id]}" if a.task_id in numbers else ""
        lines.append(f'- Assignment #{a.id}{ticket}, {names.get(a.agent_id, "?")}: "{truncate(a.title, 70)}" · {state}, ordered {age(a.created_at)} ago')
    for landing in landings:
        ticket = f" for #{numbers[landing.task_id]}" if landing.task_id in numbers else ""
        train = trains.get(landing.train_id or 0)
        if landing.status == LandingStatus.BACK:
            state = "did not pass the checks, it is being repaired"
        elif landing.status == LandingStatus.TRAIN and train and train.status == TrainStatus.BLOCKED:
            state = f"passed its checks, waits for pull request #{train.number} to be merged by hand"
        elif landing.status == LandingStatus.TRAIN and train and train.approval_waits:
            state = f"passed its checks, waits for approval from {', '.join(train.approval_waits)} on pull request #{train.number} ({age(train.finished_at or now)})"
        elif landing.status == LandingStatus.TRAIN and train and train.job_id in waits:
            state = f"its check run has not started ({age(train.created_at)}): {waits[train.job_id]}"
        elif landing.status == LandingStatus.TRAIN and train:
            state = f"being checked with {train.size - 1} other branch{'es' if train.size != 2 else ''} ({age(train.created_at)})" if train.size > 1 else f"being checked ({age(train.created_at)})"
        else:
            state = "goes on the next train"
        author = names.get(landing.agent_id or 0, "?")
        why = f" ({truncate(landing.hold_reason, 80)})" if landing.hold_reason else ""
        if landing.hold == "manager":
            lands = f"held by you{why}: it does not land until release_branch"
        elif landing.hold == "message":
            lands = f"held{why}, {age(landing.held_at or now)}: it lands once {author} hands it over again or confirms it"
        elif landing.hold == "review":
            lands = f"{landing.hold_reason or 'waits for its area review'} (#29), {age(landing.held_at or now)}: it lands with their verdict (review_verdict) or when the owner lets it land anyway"
        elif landing.hold == "next":
            lands = "handed over again: it lands with the next train, not this one"
        else:
            lands = "PlainBoard lands it"
        name = truncate(landing.title, 160) if (landing.title or "").startswith(f"{landing.branch} carrying ") else truncate(landing.branch, 60)
        lines.append(f'- Branch {name}{ticket}, {author}: {state}; {lands}')
    for train in await session.scalars(select(Train).where(Train.project_id == project_id, Train.status == TrainStatus.WAITING).order_by(Train.id)):
        repo = await session.get(Repository, train.repository_id)
        due = await landing_service.waiting_due(session, repo, train)
        start = f"starts in {duration((due - now).total_seconds())} ({due:%H:%M} UTC)" if due is not None and due > now else "starts next"
        landed = f"{train.size} landed branch{'es' if train.size != 1 else ''}"
        lines.insert(0, f"- Check run of {train.base} in {repo.name} for {landed}: waits on purpose (at most one every {repo.check_interval_minutes} min), {start} with everything landed by then; nothing to do")
    return lines[:IN_FLIGHT_LINES], max(len(lines) - IN_FLIGHT_LINES, 0)


async def red_bases(session: AsyncSession, project_id: int, now: datetime | None = None) -> list[str]:
    """For the manager's turn: base branches that fail their checks, however long ago that began, and whether
    finished branches wait for the repair. From the database, like everything in flight: who repairs it, and whether anybody does."""
    from . import landings as landing_service

    now = now or utcnow()
    lines = []
    for repo in list(await session.scalars(select(Repository).where(Repository.project_id == project_id).order_by(Repository.id))):
        red = await landing_service.red_now(session, repo.id)
        if red is None:
            continue
        fixes = [a.id for a in red.repairs]
        waiting = list(await session.scalars(select(Landing).where(Landing.repository_id == repo.id, Landing.status == LandingStatus.WAITING)))
        held = sum(1 for w in waiting if w.assignment_id not in fixes)
        open_repairs = [a for a in red.repairs if a.status in OPEN_ASSIGNMENT_STATUSES]
        checking = await session.scalar(select(Train.id).where(Train.repository_id == repo.id, Train.direct, Train.status == TrainStatus.CHECKING).limit(1))
        if open_repairs:
            repair = f"Assignment #{open_repairs[0].id} repairs it"
        elif any(w.assignment_id in fixes for w in waiting):
            repair = "Its fix is handed over and lands next"
        elif checking:
            repair = "The checks run again with what landed since"
        else:
            repair = "Nobody repairs it: delegate the repair with base_repair=true, so its branch lands while the others wait"
        checks = ", ".join(red.train.failed_checks.split("\n")[:4]) or "its checks"
        waits = (
            f"Finished branches wait for its repair ({held} now), at most {duration((red.until - now).total_seconds())} more; then they land as they are."
            if now < red.until
            else "Finished branches land again as they are, on a red base."
        )
        lines.append(f"{red.train.base} of {repo.name} has failed its checks for {duration((now - red.since).total_seconds())} ({truncate(checks, 120)}). {waits} {repair}.")
    return lines


async def open_assignments(session: AsyncSession, task_id: int) -> list[Assignment]:
    q = select(Assignment).where(Assignment.task_id == task_id, Assignment.status.in_(OPEN_ASSIGNMENT_STATUSES)).order_by(Assignment.id)
    return list((await session.scalars(q)).all())


async def worked_on(session: AsyncSession, task_ids: list[int]) -> set[int]:
    """Tickets an assignment is working on right now (a running turn, not a queued one)."""
    if not task_ids:
        return set()
    q = select(Run.task_id).where(Run.task_id.in_(task_ids), Run.assignment_id.is_not(None), Run.status == RunStatus.RUNNING)
    return set(await session.scalars(q))


async def list_tasks(
    session: AsyncSession,
    project_id: int,
    *,
    status: str | None = None,
    query: str | None = None,
    priority: str | None = None,
    label: str | None = None,
    archived: bool = False,
    limit: int | None = None,
    epic_id: int | None = None,
) -> list[Task]:
    q = select(Task).where(Task.project_id == project_id, Task.archived_at.is_not(None) if archived else Task.archived_at.is_(None))
    if epic_id is not None:
        q = q.where(Task.epic_id == epic_id)
    if status:
        q = q.where(Task.status == status)
    if priority:
        q = q.where(Task.priority == priority)
    if query:
        like = f"%{query}%"
        q = q.where(or_(Task.title.ilike(like), Task.description.ilike(like)))
    q = q.order_by(Task.archived_at.desc(), Task.number.desc()) if archived else q.order_by(Task.status, Task.position)
    if label:  # labels are a JSON list: filtered here, so the limit applies afterwards
        tasks = [t for t in (await session.scalars(q)).all() if label.lower() in (x.lower() for x in t.labels)]
        return tasks[:limit] if limit else tasks
    if limit:
        q = q.limit(limit)
    return list((await session.scalars(q)).all())


LANDING_PHASE = {LandingStatus.WAITING: "waiting", LandingStatus.TRAIN: "checking", LandingStatus.BACK: "repairing"}
LANDING_ORDER = ["waiting", "checking", "approval", "review", "repairing", "held"]  # the one shown when a ticket has several branches: the furthest from done


async def carried(session: AsyncSession, task_ids: list[int] | None = None, project_id: int | None = None) -> list[tuple[int, str, str]]:
    """Tickets whose branch a repair branch carries (landings.carry) while that one is on its way:
    (ticket id, the carrier's status, its hold). The ticket's branch is closed, the carrier has no ticket."""
    carrier = aliased(Landing)
    q = (
        select(Landing.task_id, carrier.status, carrier.hold)
        .join(carrier, carrier.id == Landing.carried_by)
        .where(Landing.status == LandingStatus.CLOSED, Landing.task_id.is_not(None), carrier.status.in_(LANDING_IN_FLIGHT))
    )
    if task_ids is not None:
        q = q.where(Landing.task_id.in_(task_ids))
    if project_id is not None:
        q = q.where(Landing.project_id == project_id)
    return [(task_id, status, hold) for task_id, status, hold in (await session.execute(q)).all()]


@event.listens_for(Session, "before_flush")
def _note_landing_changes(session: Session, _ctx, _instances) -> None:  # noqa: ANN001
    """A branch that starts or ends landing changes what its ticket's card shows: remember the ticket until the commit."""
    for obj in (*session.new, *session.dirty):
        if not isinstance(obj, Landing) or not (obj in session.new or inspect(obj).attrs.status.history.has_changes() or inspect(obj).attrs.hold.history.has_changes()):
            continue
        if obj.task_id:
            session.info.setdefault("landing_tasks", set()).add(obj.task_id)
        if obj.id:  # the tickets of the branches it carries show its way
            session.info.setdefault("landing_carriers", set()).add(obj.id)


@event.listens_for(Session, "after_rollback")
def _forget_landing_changes(session: Session) -> None:
    session.info.pop("landing_tasks", None)
    session.info.pop("landing_carriers", None)


_publishing: set[asyncio.Task] = set()


@event.listens_for(Session, "after_commit")
def _publish_landing_changes(session: Session) -> None:
    ids = session.info.pop("landing_tasks", None)
    carriers = session.info.pop("landing_carriers", None)
    if ids or carriers:
        job = asyncio.get_running_loop().create_task(_publish_tasks(sorted(ids or ()), sorted(carriers or ())))
        _publishing.add(job)
        job.add_done_callback(_publishing.discard)


async def _publish_tasks(ids: list[int], carriers: list[int] = ()) -> None:  # type: ignore[assignment]
    from ..db import sessionmaker

    try:
        async with sessionmaker()() as session:
            if carriers:
                q = select(Landing.task_id).where(Landing.carried_by.in_(carriers), Landing.task_id.is_not(None))
                ids = sorted({*ids, *await session.scalars(q)})
            for task_id in ids:
                await publish_task_id(session, task_id)
    except Exception:  # noqa: BLE001 - a missed card refresh must not break the landing
        log.warning("Could not publish landing change for tickets %s", ids, exc_info=True)


async def task_outs(session: AsyncSession, tasks: list[Task]) -> list[TaskOut]:
    if not tasks:
        return []
    ids = [t.id for t in tasks]
    comments = dict((await session.execute(select(Comment.task_id, func.count()).where(Comment.task_id.in_(ids)).group_by(Comment.task_id))).all())
    files = dict((await session.execute(select(Attachment.task_id, func.count()).where(Attachment.task_id.in_(ids)).group_by(Attachment.task_id))).all())
    decisions: dict[int, list[Decision]] = {}
    announced: dict[int, int] = {}
    for decision in await session.scalars(
        select(Decision).where(Decision.task_id.in_(ids), Decision.status.in_((DecisionStatus.OPEN, DecisionStatus.ANNOUNCED))).order_by(Decision.id)
    ):
        if decision.status == DecisionStatus.OPEN:
            decisions.setdefault(decision.task_id, []).append(decision)
        else:
            announced[decision.task_id] = announced.get(decision.task_id, 0) + 1
    active: dict[int, set[int]] = {}
    for task_id, agent_id in (
        await session.execute(
            select(Assignment.task_id, Assignment.agent_id).where(Assignment.task_id.in_(ids), Assignment.status.in_(OPEN_ASSIGNMENT_STATUSES))
        )
    ).all():
        active.setdefault(task_id, set()).add(agent_id)
    manager_busy = set(
        (
            await session.scalars(
                select(Run.task_id).join(Agent, Agent.id == Run.agent_id).where(
                    Run.task_id.in_(ids), Run.status.in_(ACTIVE_RUN_STATUSES), Agent.is_manager.is_(True)
                )
            )
        ).all()
    )
    landing: dict[int, str] = {}
    own = (await session.execute(select(Landing.task_id, Landing.status, Landing.hold).where(Landing.task_id.in_(ids), Landing.status.in_(LANDING_IN_FLIGHT)))).all()
    for task_id, status, hold in (*own, *await carried(session, ids)):  # a branch a repair branch carries shows that one's way
        phase = "review" if hold == "review" else "held" if hold in ("message", "manager") else LANDING_PHASE[status]
        landing[task_id] = max(landing.get(task_id, "waiting"), phase, key=LANDING_ORDER.index)
    if landing:  # passed its checks, waits for required approvers on GitHub (#28)
        on_trains = select(Landing.task_id, Train.approval_waits).join(Train, Train.id == Landing.train_id)
        waiting = on_trains.where(Landing.task_id.in_(list(landing)), Landing.status == LandingStatus.TRAIN, Train.status == TrainStatus.CHECKING)
        carrier = aliased(Landing)  # a branch a repair branch carries waits with that one's train
        by_carrier = (
            select(Landing.task_id, Train.approval_waits)
            .join(carrier, carrier.id == Landing.carried_by)
            .join(Train, Train.id == carrier.train_id)
            .where(Landing.task_id.in_(list(landing)), Landing.status == LandingStatus.CLOSED, carrier.status == LandingStatus.TRAIN, Train.status == TrainStatus.CHECKING)
        )
        for task_id, waits in (*(await session.execute(waiting)).all(), *(await session.execute(by_carrier)).all()):
            if waits and landing.get(task_id) == "checking":
                landing[task_id] = "approval"
    actions = await open_actions(session, ids)
    pauses = await _pauses(session, {t.project_id for t in tasks})
    times = await ticket_times(session, ids, OPEN_ASSIGNMENT_STATUSES)
    done_at = await _done_times(session, [t for t in tasks if t.status == TaskStatus.DONE])
    from .issues import issues_of_tasks

    linked = await issues_of_tasks(session, ids)
    out = []
    for task in tasks:
        item = TaskOut.model_validate(task)
        item.user_action = actions.get(task.id, "")
        item.done_at = done_at.get((task.project_id, task.number))
        if (spent := times.get(task.id)) is not None:
            item.work_seconds, item.working_since, item.waiting_job = spent.seconds, spent.since, spent.job
        item.landing = landing.get(task.id) if task.id not in active and task.id not in manager_busy else None
        item.comment_count = comments.get(task.id, 0)
        item.attachment_count = files.get(task.id, 0)
        item.active_agent_ids = sorted(active.get(task.id, set()))
        item.manager_active = task.id in manager_busy
        asked = decisions.get(task.id, [])
        item.open_decisions, item.open_optional_decisions = len(asked), sum(d.optional for d in asked)
        item.decide_by = min((d.decide_by for d in asked if d.optional and d.decide_by), default=None)
        item.open_kinds = sorted({str(d.kind) for d in asked if not d.optional})  # optional ones keep nobody waiting
        item.announced_requests = announced.get(task.id, 0)
        item.waiting_on, item.waiting_reason = waiting_on(item, pauses.get(task.project_id))
        if found := linked.get(task.id):
            issue, source = found
            item.issue = TaskIssue(id=issue.id, title=issue.title, url=issue.url, number=issue.number, source_name=source.name, source_kind=source.kind)
        out.append(item)
    return out


async def _done_times(session: AsyncSession, tasks: list[Task]) -> dict[tuple[int, int], datetime]:
    """When each ticket on done last moved there, from its transitions."""
    if not tasks:
        return {}
    q = (
        select(TaskTransition.project_id, TaskTransition.task_number, func.max(TaskTransition.at))
        .where(TaskTransition.project_id.in_({t.project_id for t in tasks}), TaskTransition.task_number.in_({t.number for t in tasks}), TaskTransition.status == TaskStatus.DONE)
        .group_by(TaskTransition.project_id, TaskTransition.task_number)
    )
    return {(pid, number): at for pid, number, at in (await session.execute(q)).all()}


WAITING_STATUSES = (TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.REVIEW)


async def _pauses(session: AsyncSession, project_ids: set[int]) -> dict[int, str]:
    """Per project the pause that holds its work, if any: everything, a person's pause, its limits."""
    from . import pause as pause_service  # pause -> landings -> board

    everything = await pause_service.state(session) is not None
    out: dict[int, str] = {}
    for pid, paused_at, limit_at in (await session.execute(select(Project.id, Project.paused_at, Project.limit_paused_at).where(Project.id.in_(project_ids)))).all():
        reason = "paused_everything" if everything else "project_paused" if paused_at else "limit_paused" if limit_at else ""
        if reason:
            out[pid] = reason
    return out


def waiting_on(task: TaskOut, pause: str | None) -> tuple[str | None, str]:
    """Who the ticket waits on (#19), derived and never stored: you (an open request), an agent (one works on
    it), check (its branch is checked), landing (its branch waits, is repaired or held), paused (which pause), or
    nothing. A request comes first: it waits on the user whatever else happens, in every status but done."""
    if task.archived_at is not None:
        return None, ""
    if (task.open_decisions > task.open_optional_decisions or task.user_action) and task.status != TaskStatus.DONE:  # an optional decision keeps nobody waiting
        return "you", ""
    if task.status not in WAITING_STATUSES:
        return None, ""
    if task.active_agent_ids or task.manager_active:
        return "agent", ""
    if pause:
        return "paused", pause
    if task.landing == "checking":
        return "check", ""
    if task.landing == "approval":
        return "landing", "approval"
    if task.landing:
        return "landing", task.landing
    return None, ""


async def commit_refs(session: AsyncSession, task_id: int) -> list[CommitRefOut]:
    rows = await session.scalars(select(TaskCommitRef).where(TaskCommitRef.task_id == task_id).order_by(TaskCommitRef.id))
    return [CommitRefOut.model_validate(row) for row in rows]


async def attach_commit(session: AsyncSession, task: Task, ref: CommitRefCreate, author: str) -> bool:
    sha = ref.sha.lower()
    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    result = await session.scalar(insert(TaskCommitRef).values(
        task_id=task.id, repository=ref.repository, sha=sha, url=str(ref.url) if ref.url else None,
    ).on_conflict_do_nothing(index_elements=["task_id", "repository", "sha"]).returning(TaskCommitRef.id))
    if result is None:
        return False
    await add_comment(session, task, f"Attached commit `{sha}` from `{ref.repository}`.", author_kind="system", author_name=author)
    return True


async def detach_commit(session: AsyncSession, task: Task, ref: CommitRefKey, author: str) -> bool:
    sha = ref.sha.lower()
    result = await session.scalar(delete(TaskCommitRef).where(
        TaskCommitRef.task_id == task.id, TaskCommitRef.repository == ref.repository, TaskCommitRef.sha == sha,
    ).returning(TaskCommitRef.id))
    if result is None:
        return False
    await add_comment(session, task, f"Removed commit `{sha}` from `{ref.repository}`.", author_kind="system", author_name=author)
    return True


async def task_detail(session: AsyncSession, task: Task) -> TaskDetail:
    (base,) = await task_outs(session, [task])
    detail = TaskDetail.model_validate({**dict(base), "comments": [], "attachments": [], "assignments": [], "decisions": []})
    detail.commit_refs = await commit_refs(session, task.id)
    detail.decisions = [await decision_out(session, d) for d in await list_decisions(session, task.id)]
    if state := await ticket_state.get(session, task.id):
        detail.state, detail.state_updated_at = state.text, state.updated_at
    # Only the newest comments; older ones are paged in via GET /tasks/{id}/comments.
    detail.comments = [CommentOut.model_validate(c) for c in await recent_comments(session, task.id, UI_COMMENT_PAGE)]
    detail.attachments = attachment_outs(await list_attachments(session, task.id))
    detail.assignments = [
        AssignmentOut.model_validate(a)
        for a in (await session.scalars(select(Assignment).where(Assignment.task_id == task.id).order_by(Assignment.id))).all()
    ]
    return detail


async def publish_task(session: AsyncSession, task: Task) -> None:
    (out,) = await task_outs(session, [task])
    bus.publish(task.project_id, "task.upserted", out)


async def publish_task_id(session: AsyncSession, task_id: int | None) -> None:
    if task_id is None:
        return
    task = await session.get(Task, task_id)
    if task is not None:
        await session.refresh(task)
        await publish_task(session, task)


# --- comments -------------------------------------------------------------------------------


async def add_comment(
    session: AsyncSession,
    task: Task,
    body: str,
    *,
    author_kind: str = "user",
    agent_id: int | None = None,
    author_name: str | None = None,
    by: User | None = None,
    mention_text: str | None = None,
) -> Comment:
    """``by``: the person who wrote it; ``mention_text``: where to look for @mentions (default: the body)."""
    comment = Comment(
        task_id=task.id, body=body, author_kind=author_kind, author_agent_id=agent_id, author_name=author_name, author_user_id=by.id if by and author_kind == "user" else None
    )
    session.add(comment)
    await session.commit()
    bus.publish(task.project_id, "comment.created", CommentOut.model_validate(comment))
    await publish_task(session, task)
    if author_kind != "system":
        author = by.name if by else (await mention_service.agent_name(session, agent_id) if agent_id else author_name or "")
        await mention_service.record(
            session, task.project_id, body if mention_text is None else mention_text, kind="comment", author=author, author_user_id=by.id if by else None, task_id=task.id
        )
    return comment


async def may_edit_comment(session: AsyncSession, user: User, task: Task, comment: Comment) -> bool:
    """Who may edit a comment (#35): the person who wrote it, and an owner of the project (or an admin) any,
    also those of agents and the system. One without a stored author (imported, its author deleted) only an owner:
    a name names no one (migration fork_0020 gave the ones from before authors were stored theirs)."""
    if await user_service.role_in(session, user, task.project_id) == ProjectRole.OWNER:
        return True
    return comment.author_kind == "user" and comment.author_user_id is not None and comment.author_user_id == user.id


async def edit_comment(session: AsyncSession, task: Task, comment_id: int, body: str, *, by: User) -> Comment:
    """Changes a comment's text and marks it edited. Sends no mention or push again: the edit is no new comment."""
    comment = await session.get(Comment, comment_id)
    if comment is None or comment.task_id != task.id:
        raise NotFound("Comment not found")
    if not await may_edit_comment(session, by, task, comment):
        raise ServiceError("Only its author or an owner of the project can edit this comment.", 403)
    if not body.strip():
        raise ServiceError("A comment needs text.")
    if body != comment.body:
        comment.body = body
        comment.edited_at = utcnow()
        comment.edited_by = by.name
        await session.commit()
        bus.publish(task.project_id, "comment.updated", CommentOut.model_validate(comment))
    return comment


COMMENT_PAGE = 10  # what agents see by default
UI_COMMENT_PAGE = 20  # what the ticket view loads at first


async def recent_comments(session: AsyncSession, task_id: int, limit: int = COMMENT_PAGE, *, offset: int = 0, before: int | None = None) -> list[Comment]:
    """The newest `limit` comments (after skipping `offset` newer ones, or older than id `before`), oldest first."""
    q = select(Comment).where(Comment.task_id == task_id)
    if before is not None:
        q = q.where(Comment.id < before)
    q = q.order_by(Comment.id.desc()).offset(offset).limit(limit)
    return list(reversed((await session.scalars(q)).all()))


async def count_comments(session: AsyncSession, task_id: int) -> int:
    return await session.scalar(select(func.count()).select_from(Comment).where(Comment.task_id == task_id)) or 0


# --- attachments ----------------------------------------------------------------------------


def storage_path(attachment: Attachment) -> Path:
    return get_config().uploads_dir / attachment.storage_name


def runner_path(attachment: Attachment) -> str:
    """Path of the file inside the runner container (uploads volume mounted read-only)."""
    return f"{get_config().runner_uploads_dir}/{attachment.storage_name}"


def purged_text(attachment: Attachment) -> str:
    """An attachment whose file the project's retention deleted (services/retention.py)."""
    from ..orchestration.prompts import _purged

    return _purged(attachment).capitalize()


def _remove_file(attachment: Attachment) -> None:
    from . import thumbnails

    storage_path(attachment).unlink(missing_ok=True)
    thumbnails.discard(attachment.storage_name)


# What an attachment may be shown as in the browser: told by its first bytes, not by what the uploader
# said. Everything else is only downloaded (HTML, SVG, XML, scripts...): it would run on PlainBoard's origin.
_SIGNATURES = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"), (b"%PDF-", "application/pdf"))
_TEXT_SUFFIXES = {".txt", ".log", ".md", ".markdown", ".csv", ".json", ".diff", ".patch"}  # shown as plain text, never as a page


def inline_type(path: Path, filename: str) -> str | None:
    """The type an attachment is shown inline as; None: it is downloaded only."""
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    for signature, kind in _SIGNATURES:
        if head.startswith(signature):
            return kind
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    # Videos play through a <video> element, which runs no script: told by the container's first bytes.
    if head[:4] == b"\x1a\x45\xdf\xa3":  # Matroska / WebM
        return "video/webm"
    if head[4:8] == b"ftyp":  # ISO base media: mp4, m4v, mov
        return "video/quicktime" if head[8:12] == b"qt  " else "video/mp4"
    if head[:4] == b"OggS" and Path(filename).suffix.lower() in {".ogv", ".ogg"}:
        return "video/ogg"
    if Path(filename).suffix.lower() in _TEXT_SUFFIXES:
        return "text/plain; charset=utf-8"
    return None


def _write_limited(path: Path, source: bytes | BinaryIO, max_bytes: int) -> int:
    """Writes the file without holding it in memory; stops at the limit. Returns its size."""
    if isinstance(source, bytes):
        if len(source) > max_bytes:
            raise ServiceError(f"File too large (max {get_config().max_upload_mb} MB)", 413)
        path.write_bytes(source)
        return len(source)
    size = 0
    try:
        with path.open("wb") as out:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise ServiceError(f"File too large (max {get_config().max_upload_mb} MB)", 413)
                out.write(chunk)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return size


async def store_attachment(
    session: AsyncSession,
    project_id: int,
    filename: str,
    content_type: str,
    data: bytes | BinaryIO,
    *,
    task_id: int | None = None,
    idea_id: int | None = None,
    doc_site_id: int | None = None,
    signal_id: int | None = None,
    agent_id: int | None = None,
) -> Attachment:
    """``data``: the content, or a file to read it from (an upload: never read whole into memory)."""
    max_bytes = get_config().max_upload_mb * 1024 * 1024
    suffix = Path(filename).suffix[:16]
    attachment = Attachment(
        project_id=project_id,
        task_id=task_id,
        idea_id=idea_id,
        doc_site_id=doc_site_id,
        signal_id=signal_id,
        filename=Path(filename).name[:300] or "file",
        content_type=content_type or "application/octet-stream",
        storage_name=f"{uuid.uuid4().hex}{suffix}",
        uploaded_by_agent_id=agent_id,
    )
    path = storage_path(attachment)
    path.parent.mkdir(parents=True, exist_ok=True)
    attachment.size = await asyncio.to_thread(_write_limited, path, data, max_bytes)
    session.add(attachment)
    await session.commit()
    return attachment


async def _predecessor(session: AsyncSession, task: Task, filename: str, replaces: int | None) -> int | None:
    """The current version a new file on the ticket replaces (#21): the one named, else the current file of the same name."""
    replaced = set(await session.scalars(select(Attachment.replaces_id).where(Attachment.task_id == task.id, Attachment.replaces_id.is_not(None))))
    if replaces is not None:
        earlier = await session.get(Attachment, replaces)
        if earlier is None or earlier.task_id != task.id:
            raise ServiceError(f"Attachment {replaces} is not on ticket #{task.number}")
        if earlier.id in replaced:
            newest = await current_version(session, earlier.id)
            raise ServiceError(f"Attachment {replaces} was replaced already: replace the current version {newest}")
        return earlier.id
    name = Path(filename).name[:300] or "file"
    same = select(Attachment.id).where(Attachment.task_id == task.id, Attachment.filename == name).order_by(Attachment.id.desc())
    return next((i for i in await session.scalars(same) if i not in replaced), None)


async def current_version(session: AsyncSession, attachment_id: int) -> int:
    """The newest version of the slot this attachment is in."""
    seen = {attachment_id}
    while (newer := await session.scalar(select(Attachment.id).where(Attachment.replaces_id == attachment_id).order_by(Attachment.id))) is not None and newer not in seen:
        seen.add(newer)
        attachment_id = newer
    return attachment_id


def versions(attachments: list[Attachment]) -> dict[int, tuple[int, int | None]]:
    """Per attachment of one ticket: its version number in its slot and the one that replaced it (None: current)."""
    by_id = {a.id: a for a in attachments}
    replaced_by = {a.replaces_id: a.id for a in attachments if a.replaces_id in by_id}
    out: dict[int, tuple[int, int | None]] = {}
    for a in attachments:
        number, earlier, seen = 1, a.replaces_id, {a.id}
        while earlier in by_id and earlier not in seen:
            seen.add(earlier)
            number += 1
            earlier = by_id[earlier].replaces_id
        out[a.id] = (number, replaced_by.get(a.id))
    return out


def attachment_outs(attachments: list[Attachment]) -> list[AttachmentOut]:
    found = versions(attachments)
    out = []
    for a in attachments:
        item = AttachmentOut.model_validate(a)
        item.version, item.replaced_by = found.get(a.id, (1, None))
        out.append(item)
    return out


async def replaced_among(session: AsyncSession, ids: list[int]) -> dict[int, int]:
    """Of these attachments, those a newer version replaced: id -> its current version."""
    if not ids:
        return {}
    old = set(await session.scalars(select(Attachment.replaces_id).where(Attachment.replaces_id.in_(ids))))
    return {i: await current_version(session, i) for i in ids if i in old}


async def current_ids(session: AsyncSession, ids: list[int]) -> list[int]:
    """These attachments with each replaced one swapped for its current version (#21), in order, each once."""
    newer = await replaced_among(session, list(ids))
    return list(dict.fromkeys(newer.get(i, i) for i in ids))


async def decision_out(session: AsyncSession, decision: Decision) -> DecisionOut:
    """A request still open shows the current version of its files (#21); an answered one those it was decided on."""
    out = DecisionOut.model_validate(decision)
    if decision.status in (DecisionStatus.OPEN, DecisionStatus.ANNOUNCED):
        out.attachment_ids = await current_ids(session, out.attachment_ids)
        for option in out.options:
            option.attachment_ids = await current_ids(session, option.attachment_ids)
    return out


async def attachment_out(session: AsyncSession, attachment: Attachment) -> AttachmentOut:
    """One attachment with its version on the ticket (#21), e.g. right after an upload."""
    out = AttachmentOut.model_validate(attachment)
    if attachment.task_id is not None:
        out.version, out.replaced_by = versions(await list_attachments(session, attachment.task_id)).get(attachment.id, (1, None))
    return out


async def add_attachment(
    session: AsyncSession, task: Task, filename: str, content_type: str, data: bytes | BinaryIO, *, agent_id: int | None = None, replaces: int | None = None
) -> Attachment:
    """``replaces``: the earlier version this file replaces; without it, the current file of the same name on the ticket."""
    earlier = await _predecessor(session, task, filename, replaces)
    attachment = await store_attachment(session, task.project_id, filename, content_type, data, task_id=task.id, agent_id=agent_id)
    if earlier is not None:
        attachment.replaces_id = earlier
        await session.commit()
    bus.publish(task.project_id, "attachment.created", await attachment_out(session, attachment))
    await publish_task(session, task)
    return attachment


async def list_attachments(session: AsyncSession, task_id: int) -> list[Attachment]:
    return list((await session.scalars(select(Attachment).where(Attachment.task_id == task_id).order_by(Attachment.id))).all())


async def chat_attachments(session: AsyncSession, project_id: int, ids: list[int]) -> list[Attachment]:
    """Files of a chat message (they belong to the project, not to a ticket)."""
    q = select(Attachment).where(Attachment.project_id == project_id, Attachment.task_id.is_(None), Attachment.idea_id.is_(None), Attachment.doc_site_id.is_(None), Attachment.signal_id.is_(None), Attachment.issue_id.is_(None), Attachment.id.in_(ids))
    return list((await session.scalars(q.order_by(Attachment.id))).all())


async def project_attachments(session: AsyncSession, project_id: int, ids: list[int]) -> list[Attachment]:
    """Attachments of a project by id, in the given order: from tickets and from chats. Unknown ids are an error."""
    found = {a.id: a for a in await session.scalars(select(Attachment).where(Attachment.project_id == project_id, Attachment.id.in_(ids)))}
    if missing := [i for i in ids if i not in found]:
        raise NotFound(f"Unknown attachment: {', '.join(map(str, missing))}")
    if gone := [i for i in ids if found[i].purged_at is not None]:
        raise ServiceError(f"File deleted by the retention: {', '.join(map(str, gone))}")
    return [found[i] for i in dict.fromkeys(ids)]


async def get_attachment(session: AsyncSession, attachment_id: int) -> Attachment:
    attachment = await session.get(Attachment, attachment_id)
    if attachment is None:
        raise NotFound("Attachment not found")
    return attachment


async def delete_attachment(session: AsyncSession, attachment: Attachment) -> None:
    project_id, attachment_id, task_id, idea_id = attachment.project_id, attachment.id, attachment.task_id, attachment.idea_id
    _remove_file(attachment)
    await session.delete(attachment)
    await session.commit()
    bus.publish(project_id, "attachment.deleted", {"id": attachment_id, "task_id": task_id, "idea_id": idea_id})
    await publish_task_id(session, task_id)
    if idea_id is not None:
        from . import ideas as idea_service

        if (idea := await session.get(Idea, idea_id)) is not None:
            await idea_service.publish(session, project_id, [idea])


async def list_decisions(session: AsyncSession, task_id: int) -> list[Decision]:
    return list((await session.scalars(select(Decision).where(Decision.task_id == task_id).order_by(Decision.id))).all())


def is_open(task: Task) -> bool:
    return task.status not in (TaskStatus.DONE,)


async def agent_names(session: AsyncSession, project_id: int) -> dict[int, str]:
    return {a.id: a.name for a in (await session.scalars(select(Agent).where(Agent.project_id == project_id))).all()}


async def ticket_text(session: AsyncSession, task: Task, comment_limit: int = COMMENT_PAGE, path=None, *, names: dict[int, str] | None = None) -> str:  # noqa: ANN001
    """Compact ticket description for prompts and tools. ``path``: where an attachment is (default: in the runner)."""
    from ..orchestration.prompts import ticket_brief

    if names is None:
        names = await agent_names(session, task.project_id)
    decisions = await list_decisions(session, task.id)
    comments = await recent_comments(session, task.id, comment_limit)
    total = await count_comments(session, task.id)
    project = await session.get(Project, task.project_id)
    column = ""
    if task.column_id:
        from . import columns as column_service

        column = (await column_service.names(session, task.project_id)).get(task.column_id, "")
    brief = ticket_brief(
        task, await list_attachments(session, task.id), comments, names, path or runner_path, decisions, comment_total=total, project=project, column=column,
        epic=await epic_service.ticket_line(session, task),
    )
    stands = ticket_state.lines(await ticket_state.get(session, task.id))
    work = await work_lines(session, task, names)
    return "\n\n".join(part for part in (brief, "\n".join(stands), "\n".join(work)) if part)


BRIEF_ASSIGNMENTS = 5  # finished assignments an agent sees with a ticket; older ones: list_assignments


async def work_lines(session: AsyncSession, task: Task, names: dict[int, str]) -> list[str]:
    """The work on a ticket as an agent sees it: what is open and the latest reports. A report stays
    with its assignment and is no comment, so comments are only what someone meant to say."""
    on_ticket = select(Assignment).where(Assignment.task_id == task.id)
    total = await session.scalar(select(func.count()).select_from(Assignment).where(Assignment.task_id == task.id)) or 0
    if not total:
        return []
    still_open = Assignment.status.in_(OPEN_ASSIGNMENT_STATUSES)
    newest = Assignment.id.desc()
    shown = [
        *await session.scalars(on_ticket.where(still_open).order_by(newest).limit(BRIEF_ASSIGNMENTS)),
        *await session.scalars(on_ticket.where(~still_open).order_by(newest).limit(BRIEF_ASSIGNMENTS)),
    ]
    more = f" (last {len(shown)} of {total}; older: list_assignments)" if total > len(shown) else ""
    return [f"Assignments{more}:"] + [
        f"- #{a.id} [{a.status}] {names.get(a.agent_id, '?')}: {a.title}" + (f" → {truncate(a.result, 400)}" if a.result else "") for a in sorted(shown, key=lambda a: a.id)
    ]


SPLIT_AFTER = 10  # assignments (the median ticket takes 3) after which a ticket is no longer one piece of work
SPLIT_AGAIN = 5  # ... and after how many more it is said again


async def split_hint(session: AsyncSession, task: Task) -> str:
    """Said to the manager in the moment it orders yet more work on a ticket that has outgrown one
    piece of work: no turn of its own, and nothing is said about tickets of a normal size."""
    ordered = select(func.count()).select_from(Assignment).where(Assignment.task_id == task.id, Assignment.landing_id.is_(None), Assignment.train_id.is_(None))
    count = await session.scalar(ordered) or 0
    if count < SPLIT_AFTER or (count - SPLIT_AFTER) % SPLIT_AGAIN:
        return ""
    await flow_log.record(session, task.project_id, "ticket.split_hint", task_id=task.id, assignments=count)
    return (
        f" Ticket #{task.number} has {count} assignments now, more than one ticket should carry: nobody can follow it any more. "
        "If work remains after this one, split it into smaller tickets (create_tasks), each with one result, and finish this ticket instead of ordering more on it."
    )
