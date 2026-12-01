"""The supervisor (#27-#29): PlainBoard's own agent, for the admin, across all projects.

It is a normal agent, run through the runner like every other, in the installation's hidden system project
(``Project.system``): that project is in no list (``VISIBLE``), never moves (``transfer``), and nothing
pauses it, because its moments are exactly the ones where nothing else runs ("why is nothing running?"):
"pause everything", the project pause and the limit pause never hold its turns (``RunManager._dispatch_once``),
it takes no project's or owner's slot, and ``pause_team`` leaves it alone. The limit pause stops projects at
``accounts.SWITCH_AT``; the rest of a subscription is the supervisor's (a small model by default). When no
subscription has room at all it answers without a model (``plain_answer``).

It reads every project with admin rights and never writes: every change is a ``Proposal`` that only a press
carries out (``carry_out``), through the same services as the web UI.
"""

from __future__ import annotations

from sqlalchemy import false, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Agent, Attachment, Decision, DecisionStatus, Message, Project, Proposal, ProposalStatus, Run, RunStatus, Task, User, utcnow
from ..schemas import TaskCreate
from . import agents as agent_service
from . import health as health_service
from . import settings as settings_service
from .errors import NotFound, ServiceError
from .util import truncate

SLUG = "plainboard-system"
NAME = "PlainBoard"
AGENT_NAME = "Supervisor"
CONTEXT_LIMIT = 80_000  # summarized early: a long chat is mostly old news
KEEP_RECENT = 8
KINDS = ("ticket", "comment", "answer", "message", "pause", "resume")
WORKING = "working"  # pressed yes, being carried out
VISIBLE = Project.system == false()  # every list of projects a person or an agent reads


async def project(session: AsyncSession) -> Project:
    """The system project, made the first time it is needed."""
    found = await session.scalar(select(Project).where(Project.system.is_(True)))
    if found is not None:
        return found
    slug = SLUG
    while await session.scalar(select(Project.id).where(Project.slug == slug)) is not None:
        slug += "-x"
    found = Project(name=NAME, slug=slug, system=True, semantic_search=False, limit_pause=False, description="PlainBoard's own project: the supervisor.")
    session.add(found)
    try:
        await session.commit()
    except IntegrityError:  # made by another request at the same moment
        await session.rollback()
        return await session.scalar(select(Project).where(Project.system.is_(True)))
    return found


async def agent(session: AsyncSession) -> Agent:
    """The supervisor, made with the system project. Its model is the installation's summary model: small and cheap."""
    project_id = (await project(session)).id
    supervisors = select(Agent).where(Agent.project_id == project_id, Agent.supervisor.is_(True)).order_by(Agent.id)
    found = await session.scalar(supervisors)
    if found is not None:
        return found
    values = await settings_service.get_all(session)
    found = Agent(
        project_id=project_id,
        name=AGENT_NAME,
        slug="supervisor",
        role="Supervisor",
        supervisor=True,
        provider=values["default_provider"],
        model=values["default_summary_model"],
        toolset="none",  # it reads through its tools only: no shell, no files
        context_limit_tokens=CONTEXT_LIMIT,
        keep_recent_messages=KEEP_RECENT,
        summary_model=values["default_summary_model"],
        color="#0f766e",
    )
    found.mcp_servers, found.repositories = [], []
    session.add(found)
    try:
        await session.commit()
    except IntegrityError:  # made by another request at the same moment (the slug is unique per project)
        await session.rollback()
        return await session.scalar(supervisors)
    first = await session.scalar(supervisors)
    if first is not None and first.id != found.id:  # two first uses at the same moment: the older one stays
        await session.delete(found)
        await session.commit()
        return first
    return found


def is_system(project_: Project | None) -> bool:
    return bool(project_ is not None and project_.system)


async def system_ids(session: AsyncSession) -> set[int]:
    return set(await session.scalars(select(Project.id).where(Project.system.is_(True))))


async def find_project(session: AsyncSession, name: str) -> Project:
    """A project by its name, slug or id, as the supervisor names it."""
    text = (name or "").strip()
    q = select(Project).where(VISIBLE)
    if text.isdigit() and (found := await session.scalar(q.where(Project.id == int(text)))):
        return found
    for cond in (func.lower(Project.name) == text.lower(), Project.slug == text.lower(), func.lower(Project.name).like(f"%{text.lower()}%")):
        rows = list(await session.scalars(q.where(cond)))
        if len(rows) == 1:
            return rows[0]
        if len(rows) > 1:
            raise ServiceError(f"'{name}' fits several projects: " + ", ".join(p.name for p in rows))
    raise NotFound(f"No project '{name}'. Projects: " + ", ".join(p.name for p in await session.scalars(q.order_by(Project.name))))


# --- what it says without a model -----------------------------------------------------------------


async def overview(session: AsyncSession, runners) -> str:
    """Health, and per project what runs and what waits for the user: plain lines."""
    out = await health_service.check(session, runners, None)
    lines = [("Blocking: " if i.blocking else "Note: ") + health_service.describe(i) for i in out.issues] or ["Nothing is paused, every runner is connected."]
    running = dict((await session.execute(select(Run.project_id, func.count()).where(Run.status == RunStatus.RUNNING).group_by(Run.project_id))).all())
    queued = dict((await session.execute(select(Run.project_id, func.count()).where(Run.status == RunStatus.QUEUED).group_by(Run.project_id))).all())
    asked: dict[int, int] = {}
    later: dict[int, int] = {}
    q = select(Decision.project_id, Decision.status, func.count()).where(Decision.status.in_((DecisionStatus.OPEN, DecisionStatus.ANNOUNCED)))
    for pid, status, count in (await session.execute(q.group_by(Decision.project_id, Decision.status))).all():
        (asked if status == DecisionStatus.OPEN else later)[pid] = count
    lines.append("")
    for p in await session.scalars(select(Project).where(VISIBLE).order_by(Project.name)):
        facts = [f"{running[p.id]} running" if running.get(p.id) else "", f"{queued[p.id]} queued" if queued.get(p.id) else "",
                 f"{asked[p.id]} for the user" if asked.get(p.id) else "", f"{later[p.id]} needed later" if later.get(p.id) else ""]  # fmt: skip
        lines.append(f"{p.name}: " + (", ".join(f for f in facts if f) or "quiet"))
    return "\n".join(lines).strip()


async def open_requests(session: AsyncSession, project_id: int | None = None, limit: int = 20) -> list[tuple[Decision, Project, Task]]:
    q = (
        select(Decision, Project, Task)
        .join(Project, Project.id == Decision.project_id)
        .join(Task, Task.id == Decision.task_id)
        .where(Decision.status == DecisionStatus.OPEN, VISIBLE)
        .order_by(Decision.id)
    )
    if project_id is not None:
        q = q.where(Decision.project_id == project_id)
    return [tuple(row) for row in (await session.execute(q.limit(limit))).all()]  # type: ignore[misc]


def request_line(decision: Decision, project_: Project, task: Task) -> str:
    options = " / ".join(o.get("label", "") for o in decision.options or [])
    return f"R{decision.id} [{decision.kind}] {project_.name} #{task.number} {task.title}: {truncate(decision.question, 200)}" + (f" ({options})" if options else "")


async def plain_answer(session: AsyncSession, runners, until: str = "", why: str = "") -> str:
    """The answer when no model can run: the data, and when the model is back (or why it cannot run)."""
    rows = await open_requests(session)
    head = f"The supervisor's model cannot run ({why.rstrip('.')}), so this is the plain status." if why else (
        "No subscription has room for the supervisor's model right now" + (f" (back {until})" if until else "") + ", so this is the plain status. Ask again then."
    )
    parts = [
        head,
        await overview(session, runners),
    ]
    if rows:
        parts.append("Waiting for you:\n" + "\n".join(request_line(*r) for r in rows))
    return "\n\n".join(parts)


# --- files with an answer -------------------------------------------------------------------------

SHOW_LIMIT = 10  # what one Telegram media group holds


async def request_files(session: AsyncSession, decision: Decision) -> list[tuple[int, str]]:
    """The files of a request and of its options, as (id, name): the current versions while it is open, those it
    was decided on afterwards (``board.decision_out``). What ``show_files`` is given to show them."""
    from . import board as board_service

    out = await board_service.decision_out(session, decision)
    ids = list(dict.fromkeys([*out.attachment_ids, *(a for option in out.options for a in option.attachment_ids)]))
    if not ids:
        return []
    names = dict((await session.execute(select(Attachment.id, Attachment.filename).where(Attachment.id.in_(ids)))).all())
    return [(i, names[i]) for i in ids if i in names]


async def show_files(session: AsyncSession, attachment_ids: list[int], *, run_id: int | None) -> list[Attachment]:
    """Files of any project shown with the supervisor's answer (#51), e.g. the pictures a decision is about: a
    message of their own in its conversation, as an agent's ``send_files`` makes one. The web chat shows them, and
    Telegram sends the pictures (``shown``). Nothing is copied or changed: the files stay with their project."""
    ids = list(dict.fromkeys(attachment_ids))[:SHOW_LIMIT]
    found = {a.id: a for a in await session.scalars(select(Attachment).where(Attachment.id.in_(ids)))} if ids else {}
    if missing := [i for i in ids if i not in found]:
        raise NotFound(f"Unknown attachment: {', '.join(map(str, missing))}")
    if gone := [i for i in ids if found[i].purged_at is not None]:
        raise ServiceError(f"File deleted by the retention: {', '.join(map(str, gone))}")
    files = [found[i] for i in ids]
    if not files:
        raise ServiceError("Give attachment_ids")
    await agent_service.send_files(session, await agent(session), files, run_id=run_id)
    return files


async def shown(session: AsyncSession, run_id: int) -> list[Attachment]:
    """What the supervisor showed in a turn (``show_files``), in the order shown."""
    ids: list[int] = []
    for meta in await session.scalars(select(Message.meta).where(Message.run_id == run_id, Message.kind == "files").order_by(Message.id)):
        ids += [item["id"] for item in (meta or {}).get("attachments", [])]
    ids = list(dict.fromkeys(ids))
    found = {a.id: a for a in await session.scalars(select(Attachment).where(Attachment.id.in_(ids)))} if ids else {}
    return [found[i] for i in ids if i in found]


# --- proposals ------------------------------------------------------------------------------------


async def propose(session: AsyncSession, kind: str, summary: str, data: dict, *, project_id: int | None, run_id: int | None) -> Proposal:
    if kind not in KINDS:
        raise ServiceError(f"Unknown kind {kind}")
    proposal = Proposal(kind=kind, summary=truncate(summary, 2000), data=data, project_id=project_id, run_id=run_id if run_id and run_id > 0 else None)
    session.add(proposal)
    await session.commit()
    return proposal


async def get_proposal(session: AsyncSession, proposal_id: int) -> Proposal:
    proposal = await session.get(Proposal, proposal_id)
    if proposal is None:
        raise NotFound("Proposal not found")
    return proposal


async def of_run(session: AsyncSession, run_id: int) -> list[Proposal]:
    return list(await session.scalars(select(Proposal).where(Proposal.run_id == run_id).order_by(Proposal.id)))


async def _claim(session: AsyncSession, proposal: Proposal, status: str) -> bool:
    """Takes the open proposal for one press; a second press at the same moment (web and Telegram) gets False."""
    claimed = await session.execute(update(Proposal).where(Proposal.id == proposal.id, Proposal.status == ProposalStatus.OPEN).values(status=status, decided_at=utcnow()))
    await session.commit()
    await session.refresh(proposal)
    return claimed.rowcount == 1


async def decline(session: AsyncSession, proposal: Proposal, result: str = "Declined") -> bool:
    """Drops an open proposal; False when a press elsewhere took it first."""
    if not await _claim(session, proposal, ProposalStatus.DECLINED):
        return False
    proposal.result = result
    await session.commit()
    await _tell(session, proposal)
    return True


async def recover(session: AsyncSession) -> None:
    """At start: a proposal a restart cut off while it was carried out may or may not have happened. It is not done
    again; the admin is told to look."""
    rows = list(await session.scalars(select(Proposal).where(Proposal.status == WORKING)))
    for proposal in rows:
        proposal.status, proposal.decided_at = ProposalStatus.FAILED, utcnow()
        proposal.result = "PlainBoard restarted while this was carried out: it may or may not have happened. Check the project."
    if rows:
        await session.commit()


async def _tell(session: AsyncSession, proposal: Proposal) -> None:
    """The supervisor reads with its next turn what became of its proposal; no turn is spent on it."""
    from ..orchestration import inbox

    await inbox.push(session, (await agent(session)).id, f"P{proposal.id} ({proposal.kind}): {proposal.status}. {proposal.result}")


async def carry_out(
    session: AsyncSession, runs, proposal: Proposal, user: User | None, *, attachment_ids: list[int] | None = None, shown_only: bool = False
) -> Proposal:
    """The user said yes: do it the way the web UI does. A proposal is carried out once."""
    from . import board as board_service
    from . import decisions as decision_service
    from . import users as user_service

    if not await _claim(session, proposal, WORKING):
        return proposal
    proposal_id = proposal.id  # a rollback below expires the row
    data = proposal.data or {}
    try:
        target = await session.get(Project, proposal.project_id) if proposal.project_id else None
        if proposal.project_id and target is None:
            raise NotFound("The project is gone")
        author = await user_service.author(session, user, target.id) if target else None
        name = (user.name if user else "") or "Admin"
        if proposal.kind == "ticket":
            task = await board_service.create_task(session, target.id, TaskCreate(title=data["title"], description=data.get("description", ""),
                                                                                  priority=data.get("priority") or "medium", status=data.get("status") or "backlog"))  # fmt: skip
            result = f"Ticket #{task.number} created in {target.name}"
        elif proposal.kind == "comment":
            task = await board_service.get_task_by_number(session, target.id, int(data["number"]))
            comment = await board_service.add_comment(session, task, data["text"], author_name=author, by=user)
            await runs.comment_added(session, task, comment)
            result = f"Comment added to #{task.number}"
        elif proposal.kind == "answer":
            decision = await decision_service.get(session, int(data["request_id"]))
            if decision.status != DecisionStatus.OPEN:
                raise ServiceError("That request is no longer open")
            await decision_service.respond(
                session, runs, decision, option_index=data.get("option"), text=data.get("text") or "", author=author,
                attachment_ids=attachment_ids, shown_only=shown_only, user=user,
            )
            result = f"Answered R{decision.id}"
        elif proposal.kind == "message":
            to = await session.get(Agent, int(data["agent_id"])) if data.get("agent_id") else await agent_service.get_manager(session, target.id)
            if to is None or to.project_id != target.id:
                raise NotFound("That agent is gone")
            await runs.chat(session, to, data["text"], author=author)
            result = f"Sent to {to.name} in {target.name}"
        elif proposal.kind == "pause":
            if target is None:
                await runs.pause_all(session, name)
                result = "Everything is paused"
            else:
                await runs.pause_project(session, target, name)
                result = f"{target.name} is paused"
        else:  # resume
            if target is None:
                await runs.resume_all(session)
                result = "Everything goes on"
            else:
                await runs.resume_project(session, target)
                result = f"{target.name} goes on"
        proposal = await session.get(Proposal, proposal_id) or proposal
        proposal.status, proposal.result = ProposalStatus.DONE, result
    except (ServiceError, KeyError, ValueError) as exc:
        await session.rollback()
        proposal = await session.get(Proposal, proposal_id) or proposal
        proposal.status, proposal.result = ProposalStatus.FAILED, truncate(str(exc) or type(exc).__name__, 500)
    proposal.decided_at = utcnow()
    await session.commit()
    await _tell(session, proposal)
    return proposal


# --- the conversation -----------------------------------------------------------------------------


async def send(session: AsyncSession, runs, text: str, user: User | None, *, channel: str = "web") -> tuple[Run | None, str]:
    """A message from the admin. Returns the queued turn, or, when no subscription has room, None and the plain
    answer, which is stored in the chat at once: the supervisor still answers when no model can."""
    from datetime import UTC, datetime

    from ..events import bus
    from ..models import Message
    from ..schemas import MessageOut
    from . import accounts as account_service

    text = text.strip()
    if not text:
        raise ServiceError("Write something.")
    me = await agent(session)
    where = runs.runners.where(me.project_id)  # only subscriptions signed in on its runner count as room
    until = await account_service.used_up_until(session, me, where)
    why = ""
    if not until and await account_service.all_used_up(session, me, where):
        why = "every subscription it may use is used up, and when one resets is not known"
    if not until and not why:  # no subscription it may use, or none signed in: no model either
        if await account_service.pick(session, me.provider, me, where=where) is None:
            why = await account_service.shut_out(session, me.provider, me) or await account_service.not_signed_in(session, me.provider, me, where)
    if until or why:
        zone = (await settings_service.get_all(session))["timezone"]
        from zoneinfo import ZoneInfo

        back = datetime.fromtimestamp(until, UTC).astimezone(ZoneInfo(zone)).strftime("%a %H:%M") if until else ""
        answer = await plain_answer(session, runs.runners, back, why)
        conv = await agent_service.conversation_for(session, me.id)
        author = user.name if user else None
        rows = [
            Message(conversation_id=conv.id, role="user", kind="text", content=text, meta={"trigger": "chat", "author": author, "channel": channel} if author else {"trigger": "chat", "channel": channel}),
            Message(conversation_id=conv.id, role="assistant", kind="text", content=answer, meta={"plain": True}),
        ]
        session.add_all(rows)
        await session.commit()
        for row in rows:
            bus.publish(me.project_id, "message.created", MessageOut.model_validate(row))
        return None, answer
    run = await runs.chat(session, me, text, author=user.name if user else None)
    return run, ""


async def start_fresh(session: AsyncSession, runs) -> None:
    """``/neu``: the next message starts a new conversation, without the old one or its summary."""
    from ..models import Message

    me = await agent(session)
    for run_id in await session.scalars(select(Run.id).where(Run.agent_id == me.id, Run.status.in_((RunStatus.QUEUED, RunStatus.RUNNING)))):
        await runs.cancel_run(run_id)  # a turn still on its way would bring the old session back
    conv = await agent_service.conversation_for(session, me.id)
    top = await session.scalar(select(func.max(Message.id)).where(Message.conversation_id == conv.id)) or 0
    marker = await runs.context.new_topic(session, conv, f"fresh:{top}", before_id=top + 1)
    if marker is not None:
        from ..events import bus
        from ..schemas import MessageOut

        bus.publish(me.project_id, "message.created", MessageOut.model_validate(marker))
    await session.execute(
        update(Proposal).where(Proposal.status == ProposalStatus.OPEN).values(status=ProposalStatus.DECLINED, decided_at=utcnow(), result="Conversation started anew")
    )  # only what is still open: a press at the same moment keeps its proposal
    await session.commit()
    await agent_service.publish(session, me)


async def decide(session: AsyncSession, runs, proposal: Proposal, action: str, user: User | None, text: str = "", *, channel: str = "web", attachment_ids: list[int] | None = None, shown_only: bool = False) -> tuple[Proposal, Run | None, str]:
    """A press on a proposal: yes carries it out, no drops it, change drops it and asks the supervisor for a new one."""
    if proposal.status != ProposalStatus.OPEN:
        return proposal, None, ""
    if action == "yes":
        return await carry_out(session, runs, proposal, user, attachment_ids=attachment_ids, shown_only=shown_only), None, ""
    if action == "no":
        await decline(session, proposal)
        await session.refresh(proposal)
        return proposal, None, ""
    if action == "change":
        if not text.strip():
            raise ServiceError("Say what should change.")
        if not await _claim(session, proposal, ProposalStatus.DECLINED):
            return proposal, None, ""  # pressed yes or no elsewhere first
        proposal_id = proposal.id
        try:
            run, plain = await send(session, runs, f"Change P{proposal_id}: {text.strip()}", user, channel=channel)
        except Exception:  # the change did not reach the supervisor: the proposal is open again, to try once more
            await session.rollback()
            await session.execute(
                update(Proposal).where(Proposal.id == proposal_id, Proposal.status == ProposalStatus.DECLINED).values(status=ProposalStatus.OPEN, decided_at=None)
            )
            await session.commit()
            raise
        # no run: no model will make a new proposal, so it stays closed and says nothing was changed
        proposal.result = "Replaced by a changed proposal" if run is not None else "Closed unchanged: the supervisor had no model for the change"
        await session.commit()
        await _tell(session, proposal)
        return proposal, run, plain
    raise ServiceError("yes, no or change")
