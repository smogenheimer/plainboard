"""Decisions: the manager asks the user on a ticket; the user picks an option or answers freely.

The team waits for a normal decision, however long it takes. It doesn't wait for an optional one: if
the user doesn't choose, the manager decides, at the limit it set (``due``, looked at by
``orchestration/standstill.py``) or, without one, at the latest when the team rests
(``services/standstill.py``). PlainBoard itself never takes the recommended option: things may have
changed since it was asked.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import Agent, Attachment, Decision, DecisionKind, DecisionStatus, Project, Task, User, utcnow
from ..schemas import DecisionOption, DecisionOut
from . import board as board_service
from . import columns as column_service
from . import mentions as mention_service
from .errors import NotFound, ServiceError
from .timing import duration

LINK = re.compile(r"https?://\S+|/preview/\d+")  # a page, a pull request, a running preview


async def get(session: AsyncSession, decision_id: int) -> Decision:
    decision = await session.get(Decision, decision_id)
    if decision is None:
        raise NotFound("Decision not found")
    return decision


async def get_in_project(session: AsyncSession, project_id: int, decision_id: int) -> Decision:
    decision = await get(session, decision_id)
    if decision.project_id != project_id:
        raise NotFound("Decision not found")
    return decision


async def _publish(session: AsyncSession, decision: Decision, task: Task) -> None:
    bus.publish(decision.project_id, "decision.upserted", await board_service.decision_out(session, decision))
    await board_service.publish_task(session, task)


async def create(
    session: AsyncSession,
    task: Task,
    question: str,
    *,
    kind: str = DecisionKind.DECISION,
    details: str = "",
    options: list[DecisionOption] | None = None,
    attachment_ids: list[int] | None = None,
    agent_id: int | None = None,
    evidence: bool = False,
    no_evidence_reason: str = "",
    announce: bool = False,
    announced_id: int | None = None,
    train_id: int | None = None,
    defer_publish: bool = False,
    column_changes: list[dict] | None = None,
    optional: bool = False,
    recommended: int | None = None,
    decide_in_minutes: int | None = None,
) -> Decision:
    """``evidence``: a decision or review must show what it is about (#20): an attachment or a link, else
    ``no_evidence_reason`` says why there is none (shown to the user). An action asks the user for it instead.
    ``announce`` (#18): only say now what will be asked later; not the user's turn, no evidence yet. ``announced_id``:
    ask such an announced request now, with this question. ``optional`` (a decision the team does not wait for):
    ``recommended`` is the index of the option the manager would choose, ``decide_in_minutes`` when it decides."""
    earlier = None
    if announced_id is not None:
        earlier = await session.get(Decision, announced_id)
        if earlier is None or earlier.task_id != task.id or earlier.status != DecisionStatus.ANNOUNCED:
            raise ServiceError(f"No announced request {announced_id} on ticket #{task.number}")
    if announce:
        evidence = False
    options = options or []
    if kind == DecisionKind.REVIEW and not options:  # a review is approved or sent back
        options = [DecisionOption(label="Approve"), DecisionOption(label="Request changes")]
    if kind == DecisionKind.ACTION and options:
        raise ServiceError("An action has no options: the user says when it is done")
    if optional and kind == DecisionKind.ACTION:
        raise ServiceError("An action cannot be optional: only the user can do it")
    if not optional and (recommended is not None or decide_in_minutes is not None):
        raise ServiceError("Only an optional decision has a recommendation and a time limit: the team waits for a normal one")
    if optional and options and recommended is None:
        raise ServiceError("An optional decision with options needs the recommended one: what you would choose")
    if recommended is not None and not 0 <= recommended < len(options):
        raise ServiceError("The recommended option is not one of the options")
    attachment_ids = attachment_ids or []
    wanted = set(attachment_ids) | {i for option in options for i in option.attachment_ids}
    if evidence and kind != DecisionKind.ACTION:
        texts = [question, details, *(o.description for o in options)]
        if not wanted and not any(LINK.search(t or "") for t in texts):
            if not no_evidence_reason.strip():
                raise ServiceError(
                    "No evidence: attach what the user decides on (attach_file, then attachment_ids), link it in details, "
                    "or say why there is none (no_evidence_reason)."
                )
            details = (details.rstrip() + "\n\n" if details.strip() else "") + f"_No evidence: {no_evidence_reason.strip()}_"
    if wanted:
        known = set((await session.scalars(select(Attachment.id).where(Attachment.task_id == task.id, Attachment.id.in_(wanted)))).all())
        if missing := sorted(wanted - known):
            raise ServiceError(f"Attachments not on ticket #{task.number}: {', '.join(map(str, missing))}")
        if old := await board_service.replaced_among(session, sorted(wanted)):  # the user decides on what is current (#21)
            raise ServiceError("Replaced by a newer version: " + ", ".join(f"{i} (current: {new})" for i, new in old.items()))
    values = dict(
        kind=kind, question=question, details=details, options=[option.model_dump() for option in options], attachment_ids=attachment_ids,
        status=DecisionStatus.ANNOUNCED if announce else DecisionStatus.OPEN,
        optional=optional, recommended_option=recommended,
        decide_by=utcnow() + timedelta(minutes=decide_in_minutes) if decide_in_minutes is not None else None,
    )
    if earlier is not None:  # the announced one becomes the request: one entry, from "later" to "now"
        decision = earlier
        for key, value in values.items():
            setattr(decision, key, value)
        decision.created_at = utcnow()
    else:
        decision = Decision(project_id=task.project_id, task_id=task.id, requested_by_agent_id=agent_id, train_id=train_id, column_changes=column_changes, **values)
        session.add(decision)
    if not defer_publish:
        await session.commit()
        await publish_created(session, decision, task)
    return decision


async def publish_created(session: AsyncSession, decision: Decision, task: Task) -> None:
    """Publish a request after its transaction has committed."""
    await _publish(session, decision, task)
    text = "\n\n".join([decision.question, decision.details, *(f"{o['label']}: {o.get('description', '')}" for o in decision.options)])
    await mention_service.record(session, task.project_id, text, kind="decision", author=await mention_service.agent_name(session, decision.requested_by_agent_id), task_id=task.id)


def answer_summary(decision: Decision) -> str:
    """The answer in words, for comments and agent updates."""
    parts = []
    if decision.answer_option is not None:
        parts.append(decision.options[decision.answer_option]["label"])
    if decision.answer_text:
        parts.append(decision.answer_text)
    return " — ".join(parts)


def line(decision: Decision, number: int | None = None) -> str:
    """An open decision as agents read it. They have no clock: a limit is said as the time that is left."""
    notes = [f"{i}. {o['label']}" for i, o in enumerate(decision.options, 1)]
    if decision.recommended_option is not None:
        notes.append(f"recommended: {decision.recommended_option + 1}")
    if decision.decide_by:
        left = (decision.decide_by - utcnow()).total_seconds()
        notes.append(f"limit in {duration(left)}" if left > 0 else "limit passed")
    return f"- Decision {decision.id}{f' on #{number}' if number else ''}: {decision.question}" + (f" ({'; '.join(notes)})" if notes else "")


async def open_optional(session: AsyncSession, project_id: int) -> list[tuple[Decision, int]]:
    """The project's open optional decisions with their ticket's number."""
    q = select(Decision, Task.number).join(Task, Task.id == Decision.task_id)
    q = q.where(Decision.project_id == project_id, Decision.status == DecisionStatus.OPEN, Decision.optional)
    return [(d, number) for d, number in (await session.execute(q.order_by(Decision.id))).all()]


def notes(optional: list[tuple[Decision, int]]) -> dict[int, str]:
    """For lists of tickets that could go on: ticket id -> which optional decisions are open on it."""
    out: dict[int, str] = {}
    for d, _ in optional:
        limit = f", limit in {duration((d.decide_by - utcnow()).total_seconds())}" if d.decide_by and d.decide_by > utcnow() else ""
        out[d.task_id] = out.get(d.task_id, "") + f" (optional decision {d.id} open{limit})"
    return out


async def due(session: AsyncSession, project: Project, now: datetime) -> tuple[Agent, list[tuple[Decision, int]]] | None:
    """Optional decisions whose limit has passed and that nobody has told the manager of yet, and that manager."""
    passed = [(d, number) for d, number in await open_optional(session, project.id) if d.decide_by and d.decide_by <= now and d.reminded_at is None]
    if not passed:
        return None
    manager = await session.scalar(select(Agent).where(Agent.project_id == project.id, Agent.is_manager, Agent.enabled))
    return (manager, passed) if manager else None


HOW_TO_DECIDE = "resolve_decision with decided_myself and the reason in note; withdraw what no longer matters. The recommendation is from when it was asked: check that it still fits."


def due_text(passed: list[tuple[Decision, int]]) -> str:
    return "PlainBoard: the user has not answered these optional decisions and their time limit has passed. Decide now and go on with the work: " + HOW_TO_DECIDE + "\n" + "\n".join(line(d, number) for d, number in passed)


async def _close(session: AsyncSession, decision: Decision, status: DecisionStatus, **values: object) -> None:
    """Whoever closes it first wins: the user and the manager may answer at the same moment."""
    closed = await session.execute(update(Decision).where(Decision.id == decision.id, Decision.status == DecisionStatus.OPEN).values(status=status, **values))
    if not closed.rowcount:
        await session.rollback()
        raise ServiceError("This decision is already closed", 409)
    await session.commit()
    await session.refresh(decision)


async def answer(
    session: AsyncSession, decision: Decision, *, option_index: int | None = None, text: str = "", by: str = "user", agent_id: int | None = None,
    author_name: str | None = None, attachment_ids: list[int] | None = None, shown_only: bool = False, user: User | None = None,
) -> Decision:  # fmt: skip
    """``author_name``: the person who answered, where several work in the project (``users.author``); ``user``:
    that person, so the answer's comment is theirs to edit (#35) and no one else's of the same name.
    ``by``: "user", "agent" (the manager records what the user said) or "manager" (it decided itself: optional ones only)."""
    text = text.strip()
    if decision.status != DecisionStatus.OPEN:
        raise ServiceError("This decision is already closed", 409)
    if option_index is None and not text and decision.kind != DecisionKind.ACTION:
        raise ServiceError("Pick an option or write an answer")
    if option_index is not None and option_index >= len(decision.options):
        raise ServiceError("Unknown option")
    if by == "manager" and not decision.optional:
        raise ServiceError("This is a normal decision: only the user decides it. Wait for their answer and go on with other work")
    if by == "manager" and not text:
        raise ServiceError("Say in note why you decided so")
    together = [decision]
    if decision.train_id is not None:  # a train's review asks on each of its tickets (#31): answered on one, answered on all
        others = select(Decision).where(Decision.train_id == decision.train_id, Decision.id != decision.id, Decision.status == DecisionStatus.OPEN).order_by(Decision.id)
        together += list(await session.scalars(others))
    viewed = await viewed_evidence(session, decision, attachment_ids, shown_only=shown_only)
    # Close the group in id order, each row only while it is still open: two answers that raced must not
    # overwrite each other, and a train answer writes no decision someone else already answered.
    answered_at = utcnow()
    for one in sorted(together, key=lambda d: d.id):
        values = dict(status=DecisionStatus.ANSWERED, answer_option=option_index, answer_text=text, answered_by=by, answered_at=answered_at)
        if one.id == decision.id:
            # The validated snapshot belongs to the request this answer was given on.
            values.update(attachment_ids=viewed.attachment_ids, options=[o.model_dump() for o in viewed.options])
        else:
            # The other tickets share the outcome, but their evidence was not shown by this answer: clear it
            # rather than present creation-time files (possibly replaced since) as what was decided on.
            values.update(attachment_ids=[], options=[{**option, "attachment_ids": []} for option in one.options])
        closed = await session.execute(update(Decision).where(Decision.id == one.id, Decision.status == DecisionStatus.OPEN).values(**values))
        if not closed.rowcount:
            await session.rollback()
            raise ServiceError("This decision is already closed", 409)
    await session.commit()
    for one in together:
        await session.refresh(one)
        task = await board_service.get_task(session, one.task_id)
        # The comment keeps the outcome in the ticket history that agents read.
        said = answer_summary(one)
        outcome = f"The manager decided for the user: {said}" if by == "manager" else said
        await board_service.add_comment(session, task, f"**Decision:** {one.question}\n\n{outcome}", author_kind="user" if by == "user" else "agent", agent_id=agent_id, author_name=author_name, by=user, mention_text=said)
        await _publish(session, one, task)
    return decision


def evidence_ids(decision: DecisionOut) -> list[int]:
    """The version IDs in a rendered request, including evidence specific to its options."""
    return list(dict.fromkeys([*decision.attachment_ids, *(i for option in decision.options for i in option.attachment_ids)]))


async def viewed_evidence(
    session: AsyncSession, decision: Decision, attachment_ids: list[int] | None, *, shown_only: bool = False
) -> DecisionOut:
    """Keep the evidence snapshot supplied at answer time if it still matches the request.

    ``shown_only``: the channel showed only part of the evidence (Telegram cannot send every file), so the
    supplied IDs must be among the current ones rather than cover all of them; a replaced shown file still fails."""
    out = await board_service.decision_out(session, decision)
    current = set(evidence_ids(out))
    shown = set(attachment_ids or [])
    if (not shown <= current) if shown_only else (shown != current):
        raise ServiceError("The request's attachments changed or were not shown. Refresh the request in PlainBoard before answering.", 409)
    return out


async def respond(
    session: AsyncSession, runs, decision: Decision, *, option_index: int | None = None, text: str = "", author: str | None = None,
    attachment_ids: list[int] | None = None, shown_only: bool = False, user: User | None = None,
) -> Decision:
    """Record the user's answer (or completed action) in the web UI or Telegram and notify the agent."""
    if decision.kind == DecisionKind.ACTION:
        task = await board_service.get_task(session, decision.task_id)
        await board_service.finish_user_action(session, task, text, author, decision=decision, attachment_ids=attachment_ids, shown_only=shown_only, user=user)
        await board_service.publish_task(session, task)
        await runs.user_action_done(session, task, decision.question, text, author)
        return decision
    # The manager's proposal of board columns (#26): only the user's "Apply" changes them, in the same commit as the answer.
    moved = None
    if decision.column_changes and option_index == column_service.APPLY:
        moved = await column_service.apply_changes(session, decision.project_id, decision.column_changes)
    await answer(session, decision, option_index=option_index, text=text, author_name=author, attachment_ids=attachment_ids, shown_only=shown_only, user=user)
    if moved is not None:
        await column_service.publish(session, decision.project_id)
        for task_id in moved:
            await board_service.publish_task_id(session, task_id)
    await runs.decision_answered(session, decision, author)
    return decision


async def withdraw(session: AsyncSession, decision: Decision) -> Decision:
    if decision.status not in (DecisionStatus.OPEN, DecisionStatus.ANNOUNCED):
        raise ServiceError("This decision is already closed", 409)
    decision.status = DecisionStatus.WITHDRAWN
    await session.commit()
    await _publish(session, decision, await board_service.get_task(session, decision.task_id))
    return decision
