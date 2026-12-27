"""Linked projects (#293): the manager of one passes a bug on to the other as an issue there, and hears of it again.

A link is a pair of issue sources of kind "project", one in each project, whose ``peer_id`` is the other one: what a
project reports arrives as a normal issue of the source in the other project (services/issues.py: pending list, notes,
``to_ticket``). Owners of both projects make and remove it; removing only turns the pair off, so issues, tickets and
reports stay, and linking again goes on with them.

The two sides never read each other's rows. The reporter has its own copy (``IssueReport`` with its comments): writing
back means changing that copy, at once and in the same database, so there is no outbox. It holds the state, the comments
written for it and nothing else of the other project: no tickets, agents or files. The receiver gets the title, text,
files and comments that were sent, under the reporting project's name.

``open`` until a ticket is linked, then ``accepted`` and ``in_progress`` with it, ``fixed`` once it is done (or its
manager closes the issue), ``declined`` when closed without a fix. The reporter's manager is told of answers, fixed,
declined and reopened (orchestration/issues.py), never of accepted or in progress.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Attachment, Issue, IssueComment, IssueReport, IssueReportComment, IssueSource, Project, ProjectRole, Task, TaskStatus, User, utcnow
from . import board as board_service
from . import issues as issue_service
from . import link_questions
from . import users as user_service
from .errors import NotFound, ServiceError
from .timing import duration
from .util import truncate

KIND = "project"
CLOSED = ("fixed", "declined")
WORDS = {"open": "not taken up yet", "accepted": "accepted", "in_progress": "in progress", "fixed": "fixed", "declined": "closed without a fix", "reopened": "open again"}
MAX_LINKS = 20  # per project
MAX_OPEN = 25  # open reports of one project to another
MAX_REOPENED = 3  # how often a reporter may say of one report that it is not fixed
SIMILAR_TITLE = 0.9
REMOVED = "The other project removed this issue."


def publish(project_id: int) -> None:
    issue_service.publish(project_id)


def number(report: IssueReport) -> str:
    return f"R{report.id}"


# --- links ------------------------------------------------------------------------------------------------------


@dataclass
class Link:
    project: Project  # the other one
    incoming: IssueSource  # its reports arrive here
    outgoing: IssueSource  # this project's reports arrive there


def _live():  # noqa: ANN202
    return IssueSource.kind == KIND, IssueSource.enabled.is_(True), IssueSource.peer_id.is_not(None)


def _is_live(source: IssueSource | None) -> bool:
    return source is not None and source.kind == KIND and source.enabled and source.peer_id is not None


async def links(session: AsyncSession, project_id: int) -> list[Link]:
    outgoing = {s.project_id: s for s in await session.scalars(select(IssueSource).where(*_live(), IssueSource.peer_id == project_id))}
    rows = await session.execute(select(Project, IssueSource).join(IssueSource, IssueSource.peer_id == Project.id).where(*_live(), IssueSource.project_id == project_id).order_by(Project.name, Project.id))
    return [Link(project, source, outgoing[project.id]) for project, source in rows.all() if project.id in outgoing]


async def linked(session: AsyncSession, project_id: int) -> bool:
    return await session.scalar(select(IssueSource.id).where(*_live(), IssueSource.project_id == project_id).limit(1)) is not None


async def menu_counts(session: AsyncSession, project_id: int) -> dict[str, int]:
    """Whether the issues have something to show without any issue: linked projects, own reports and questions."""
    questions = await link_questions.counts(session, project_id)
    return {
        "links": await session.scalar(select(func.count(IssueSource.id)).where(*_live(), IssueSource.project_id == project_id)) or 0,
        "reports": await session.scalar(select(func.count(IssueReport.id)).where(IssueReport.project_id == project_id)) or 0,
        "questions": questions["all"],
        "questions_open": questions["open"],
    }


async def owned(session: AsyncSession, by: User | None) -> list[Project]:
    """The projects this person may link: those with owner rights."""
    if by is None:
        return []
    mine = [project_id for project_id, role in (await user_service.roles(session, by)).items() if role == ProjectRole.OWNER]
    return list(await session.scalars(select(Project).where(Project.id.in_(mine)).order_by(Project.name, Project.id)))


async def _check_owner(session: AsyncSession, by: User | None, *project_ids: int) -> None:
    from .access import Need, require_role

    if by is None:
        raise ServiceError("Only an owner of both projects can do this.", 403)
    for project_id in project_ids:
        if await session.get(Project, project_id) is None:
            raise NotFound("Project not found")
        await require_role(session, by, project_id, Need.OWNER)


async def link(session: AsyncSession, project_id: int, other_id: int, by: User | None) -> Link:
    await _check_owner(session, by, project_id, other_id)
    if project_id == other_id:
        raise ServiceError("A project can't be linked with itself.", 422)
    for a in (project_id, other_id):
        existing = await links(session, a)
        if any(x.project.id in (project_id, other_id) for x in existing):
            raise ServiceError("These projects are linked already.", 409)
        if len(existing) >= MAX_LINKS:
            raise ServiceError(f"At most {MAX_LINKS} linked projects per project.", 409)
    pair = []
    for receiver, reporter in ((project_id, other_id), (other_id, project_id)):
        source = await session.scalar(select(IssueSource).where(IssueSource.project_id == receiver, IssueSource.peer_id == reporter))
        if source is None:
            source = IssueSource(project_id=receiver, peer_id=reporter, kind=KIND)
            session.add(source)
        source.name, source.enabled = (await session.get(Project, reporter)).name, True
        source.created_by, source.created_at = by.name[:100], utcnow()
        pair.append(source)
    try:
        await session.commit()
    except IntegrityError:  # linked by someone else at the same moment
        await session.rollback()
        raise ServiceError("These projects are linked already.", 409) from None
    for source in pair:  # linked before: what happened meanwhile
        await session.execute(update(IssueReport).where(IssueReport.source_id == source.id).values(target_name=(await session.get(Project, source.project_id)).name, updated_at=IssueReport.updated_at))
        known = select(Issue).join(IssueReport, IssueReport.issue_id == Issue.id).where(IssueReport.source_id == source.id)
        for issue in list(await session.scalars(known)):
            await tell_state(session, issue)
        await link_questions.renamed(session, source.peer_id, source.name)
    await session.commit()
    publish(project_id)
    publish(other_id)
    return next(x for x in await links(session, project_id) if x.project.id == other_id)


async def set_daily_limit(session: AsyncSession, project_id: int, other_id: int, limit: int, by: User | None) -> Link:
    """What each manager may write to the other project in 24 hours (reports and comments, or answers); 0: no limit."""
    await _check_owner(session, by, project_id, other_id)
    found = next((x for x in await links(session, project_id) if x.project.id == other_id), None)
    if found is None:
        raise NotFound("These projects are not linked.")
    found.incoming.daily_limit = found.outgoing.daily_limit = limit
    await session.commit()
    publish(project_id)
    publish(other_id)
    return found


async def unlink(session: AsyncSession, project_id: int, other_id: int, by: User | None) -> None:
    """Nothing goes over any more; issues, tickets and reports stay on both sides."""
    await _check_owner(session, by, project_id, other_id)
    if not any(x.project.id == other_id for x in await links(session, project_id)):
        raise NotFound("These projects are not linked.")
    await link_questions.end(session, project_id, other_id)
    await session.execute(update(IssueSource).where(
        IssueSource.kind == KIND, or_((IssueSource.project_id == project_id) & (IssueSource.peer_id == other_id), (IssueSource.project_id == other_id) & (IssueSource.peer_id == project_id)),
    ).values(enabled=False))  # fmt: skip
    await session.commit()
    publish(project_id)
    publish(other_id)


async def renamed(session: AsyncSession, project: Project) -> None:
    """Its linked projects show the new name (committed by the caller)."""
    await session.execute(update(IssueSource).where(*_live(), IssueSource.peer_id == project.id).values(name=project.name))
    here = select(IssueSource.id).where(*_live(), IssueSource.project_id == project.id)
    await session.execute(update(IssueReport).where(IssueReport.source_id.in_(here)).values(target_name=project.name, updated_at=IssueReport.updated_at).execution_options(synchronize_session=False))
    await link_questions.renamed(session, project.id, project.name)


async def project_goes(session: AsyncSession, project_id: int) -> list[int]:
    """The project is about to be deleted: its links end, the others keep their issues and reports. Returns them."""
    peers = [x.project.id for x in await links(session, project_id)]
    await link_questions.end(session, project_id)
    await session.execute(update(IssueSource).where(IssueSource.kind == KIND, IssueSource.peer_id == project_id).values(enabled=False))
    return peers


# --- the reporter -----------------------------------------------------------------------------------------------


async def _target(session: AsyncSession, project_id: int, name: str) -> Link:
    found = await links(session, project_id)
    wanted = name.strip().casefold()
    hits = [x for x in found if wanted in (x.project.slug.casefold(), x.project.name.strip().casefold())]
    if len(hits) != 1:
        names = ", ".join(f"{x.project.name} ({x.project.slug})" for x in found)
        raise ServiceError(f"{'Name one of' if hits else 'Not a linked project. Linked'}: {names or 'none; an owner of both projects links them in the project settings'}.", 404)
    return hits[0]


DAY = timedelta(hours=24)


@dataclass
class Quota:
    """What was sent in the last 24 hours, against a limit of that."""

    limit: int
    sent: list[datetime]

    @property
    def left(self) -> int:
        return max(0, self.limit - len(self.sent))

    @property
    def few(self) -> bool:
        return self.left <= max(1, self.limit // 5)

    @property
    def next_in(self) -> str:
        """Until one more is possible than now: the first when none is left (more than one must age out after a lower limit)."""
        frees = sorted(self.sent)[max(0, len(self.sent) - self.limit)] + DAY
        return duration(max(60.0, (frees - utcnow()).total_seconds()))


async def quota(session: AsyncSession, source: IssueSource, *, own: bool) -> Quota | None:
    """What the managers write to each other is bounded, per link and direction: the reports and comments of the reporter
    (``own``), or the answers to them. None: no limit."""
    if not source.daily_limit:
        return None
    since = utcnow() - DAY
    reports = select(IssueReport.id).where(IssueReport.source_id == source.id)
    sent = list(await session.scalars(select(IssueReportComment.created_at).where(IssueReportComment.report_id.in_(reports), IssueReportComment.own.is_(own), IssueReportComment.created_at > since)))
    if own:
        sent += await session.scalars(select(IssueReport.created_at).where(IssueReport.source_id == source.id, IssueReport.created_at > since))
    return Quota(source.daily_limit, sent)


async def open_reports(session: AsyncSession, source: IssueSource) -> int:
    return await session.scalar(select(func.count(IssueReport.id)).where(IssueReport.source_id == source.id, IssueReport.project_id == source.peer_id, IssueReport.state.not_in(CLOSED))) or 0


async def check_rate(session: AsyncSession, source: IssueSource, *, own: bool) -> None:
    now = await quota(session, source, own=own)
    if now is not None and not now.left:
        raise ServiceError(
            f"The limit of this link is reached: {now.limit} messages in 24 hours. The next one is possible in {now.next_in}: gather the rest into it. "
            'An owner of both projects can change the limit under Project settings → "Linked projects": tell the user if it is in the way.', 429,
        )  # fmt: skip


def _words(title: str) -> str:
    return " ".join(re.findall(r"\w+", title.casefold()))


async def _uploads(session: AsyncSession, project_id: int, ids: Sequence[int]) -> list[Attachment]:
    if len(ids) > issue_service.MAX_FILES:
        raise ServiceError(f"At most {issue_service.MAX_FILES} files.", 413)
    files = await board_service.project_attachments(session, project_id, list(ids)) if ids else []
    if missing := [a.filename for a in files if not board_service.storage_path(a).is_file()]:
        raise ServiceError(f"No longer there: {', '.join(missing)}.")
    return files


async def _send_files(session: AsyncSession, issue: Issue, files: Sequence[Attachment], comment: IssueComment | None = None) -> None:
    """Copies for the other project."""
    if not files:
        return
    handles = [board_service.storage_path(a).open("rb") for a in files]
    try:
        await issue_service.add_files(session, issue, [issue_service.Upload(a.filename, a.content_type, fh) for a, fh in zip(files, handles, strict=True)], comment)
    finally:
        for fh in handles:
            fh.close()


async def report(
    session: AsyncSession, project: Project, target: str, title: str, text: str, *, ticket_number: int | None = None, attachment_ids: Sequence[int] = (), author: str = "", force: bool = False,
) -> IssueReport:  # fmt: skip
    """A bug passed on to a linked project: an issue there, never a ticket by itself. ``force``: although an open
    report has a similar title (never with the same one)."""
    to = await _target(session, project.id, target)
    title, text = " ".join(title.split())[:300], text.strip()[: issue_service.MAX_BODY - 100]
    if not title or not text:
        raise ServiceError("A report needs a title and a text.", 422)
    open_ = list(await session.scalars(select(IssueReport).where(IssueReport.project_id == project.id, IssueReport.source_id == to.outgoing.id, IssueReport.state.not_in(CLOSED)).order_by(IssueReport.id)))
    words = _words(title)
    for known in open_:
        same = _words(known.title) == words
        if same or (not force and SequenceMatcher(None, _words(known.title), words).ratio() >= SIMILAR_TITLE):
            hint = "Add to it with comment_report." if same else "Add to it with comment_report, or force=true if it is another bug."
            raise ServiceError(f"Reported already: {number(known)} {truncate(known.title, 100)} ({WORDS[known.state]}). {hint}", 409)
    if len(open_) >= MAX_OPEN:
        raise ServiceError(f"{len(open_)} of your reports to {to.project.name} are still open, the most at a time.", 409)
    await check_rate(session, to.outgoing, own=True)
    task = await board_service.get_task_by_number(session, project.id, ticket_number) if ticket_number is not None else None
    files = await _uploads(session, project.id, attachment_ids)
    row = IssueReport(
        project_id=project.id, source_id=to.outgoing.id, task_id=task.id if task else None, target_name=to.project.name, author=author[:200], title=title, body=text,
        files=[a.filename for a in files],
    )  # fmt: skip
    session.add(row)
    await session.flush()
    body = text + ("\n\n(Work in the reporting project waits for this.)" if task else "")
    data = issue_service.IssueIn(external_id=number(row), number=number(row), title=title, body=body, author=project.name)
    issue, _ = await issue_service.upsert_issue(session, to.outgoing, data, commit=False)
    row.issue_id = issue.id
    await session.commit()
    await _send_files(session, issue, files)
    if task is not None:
        await board_service.add_comment(session, task, f"Reported to the linked project {to.project.name} as {number(row)}: {title}", author_kind="system")
    publish(project.id)
    publish(to.project.id)
    return row


async def get(session: AsyncSession, project_id: int, report_id: int) -> IssueReport:
    row = await session.get(IssueReport, report_id)
    if row is None or row.project_id != project_id:
        raise NotFound(f"Report {report_id} not found")
    return row


async def comment(session: AsyncSession, project: Project, report_id: int, text: str, *, author: str = "", not_fixed: bool = False, attachment_ids: Sequence[int] = ()) -> IssueReport:
    """The reporter adds to its report; ``not_fixed`` opens a closed one again, as pending and without its old ticket."""
    row = await get(session, project.id, report_id)
    source = await session.get(IssueSource, row.source_id) if row.source_id else None
    if not _is_live(source):
        raise ServiceError(f"The link to {row.target_name} is gone: nothing can be sent there.", 409)
    issue = await session.get(Issue, row.issue_id) if row.issue_id else None
    if issue is None:
        raise ServiceError(f"{row.target_name} removed this issue. Report it anew if it is still needed.", 409)
    text = text.strip()[: issue_service.MAX_BODY]
    if not text:
        raise ServiceError("A comment needs a text.", 422)
    if not_fixed and row.state not in CLOSED:
        raise ServiceError(f"{number(row)} is not closed ({WORDS[row.state]}): comment without not_fixed.", 409)
    if not_fixed and row.reopened >= MAX_REOPENED:
        raise ServiceError(f"{number(row)} was opened again {MAX_REOPENED} times already: let the user sort it out.", 409)
    await check_rate(session, source, own=True)
    files = await _uploads(session, project.id, attachment_ids)
    now = utcnow()
    session.add(IssueReportComment(report_id=row.id, own=True, author=author[:200], body=text, files=[a.filename for a in files], created_at=now))
    row.updated_at = issue.external_updated_at = now
    sent, _ = await issue_service.add_incoming_comment(session, issue, issue_service.CommentIn(body=text, author=project.name, created_at=now), commit=False)
    if not_fixed:
        row.reopened += 1
    await session.commit()
    await _send_files(session, issue, files, sent)
    if not_fixed:
        await _open_again(session, issue)
        row.news = ""  # it knows
        await session.commit()
    publish(project.id)
    publish(issue.project_id)
    return row


async def _open_again(session: AsyncSession, issue: Issue) -> None:
    """Pending and new to its manager, as when it came. A ticket that did not fix it is let go: it never moves by itself."""
    issue.state, issue.closed_as, issue.seen, issue.delivered_at = "open", "", False, None
    issue_service.require_attention(issue)
    task = await session.get(Task, issue.task_id) if issue.task_id else None
    if task is None:
        await tell_state(session, issue)
        return
    await board_service.add_comment(session, task, (
        f"Issue {issue_service._ref(issue)}: the reporter says it is not fixed. It is pending again and no longer linked to this ticket; "
        "link it here again if the work goes on in this ticket, or make a new one of it."
    ), author_kind="system")  # fmt: skip
    await issue_service.unlink(session, issue.project_id, issue.id)


async def listing(session: AsyncSession, project_id: int, which: str = "all", offset: int = 0, limit: int = 50) -> tuple[list[IssueReport], int]:
    """Its own reports, newest change first."""
    where = [IssueReport.project_id == project_id]
    if which != "all":
        where.append(IssueReport.state.in_(CLOSED) if which == "closed" else IssueReport.state.not_in(CLOSED))
    total = await session.scalar(select(func.count(IssueReport.id)).where(*where)) or 0
    return list(await session.scalars(select(IssueReport).where(*where).order_by(IssueReport.updated_at.desc(), IssueReport.id.desc()).offset(offset).limit(limit))), total


async def linked_reports(session: AsyncSession, reports: Sequence[IssueReport]) -> set[int]:
    """Those whose issue still hears and answers: the link and the issue are there."""
    ids = {r.source_id for r in reports if r.source_id}
    live = set(await session.scalars(select(IssueSource.id).where(*_live(), IssueSource.id.in_(ids)))) if ids else set()
    return {r.id for r in reports if r.issue_id and r.source_id in live}


async def comments(session: AsyncSession, report_ids: Sequence[int]) -> dict[int, list[IssueReportComment]]:
    out: dict[int, list[IssueReportComment]] = {}
    if report_ids:
        for c in await session.scalars(select(IssueReportComment).where(IssueReportComment.report_id.in_(list(report_ids))).order_by(IssueReportComment.id)):
            out.setdefault(c.report_id, []).append(c)
    return out


# --- the receiver: what goes back -------------------------------------------------------------------------------


async def _report_of(session: AsyncSession, issue: Issue) -> IssueReport | None:
    """The reporter's copy of an issue, while the projects are linked."""
    return await session.scalar(
        select(IssueReport).join(IssueSource, IssueSource.id == IssueReport.source_id).where(IssueReport.issue_id == issue.id, IssueReport.project_id == IssueSource.peer_id, *_live()).limit(1)
    )


async def tell_state(session: AsyncSession, issue: Issue) -> None:
    """The reporter's copy gets the state the issue and its ticket have now."""
    row = await _report_of(session, issue)
    if row is None:
        return
    task = await session.get(Task, issue.task_id) if issue.task_id else None
    if issue.state == "closed":
        state = issue.closed_as or "fixed"
    elif task is None:
        state = "open"
    else:
        state = "accepted" if task.status in (TaskStatus.BACKLOG, TaskStatus.TODO) else "in_progress"
    await _set_state(session, row, state)


async def _set_state(session: AsyncSession, row: IssueReport, state: str) -> None:
    if state == row.state:
        return
    before, row.state, row.updated_at = row.state, state, utcnow()
    if state in CLOSED:
        row.news = state
    elif before in CLOSED:  # not told of the end yet: nothing happened for its manager
        row.news = "" if row.news in CLOSED else "reopened"
    await session.commit()
    if state in CLOSED or before in CLOSED:
        task = await session.get(Task, row.task_id) if row.task_id else None
        if task is not None:
            await board_service.add_comment(session, task, f"{number(row)} ({truncate(row.title, 100)}) is {WORDS['reopened' if before in CLOSED and state not in CLOSED else state]} in {row.target_name}.", author_kind="system")
    publish(row.project_id)


async def answer(session: AsyncSession, issue: Issue, source: IssueSource, comment: IssueComment) -> None:
    """A reply, under the project's name only: who wrote it is not the other project's business."""
    row = await _report_of(session, issue)
    if row is None:
        raise ServiceError(f"The link to {source.name} is gone: nobody there would read it.", 409)
    now = utcnow()
    comment.sent_at = now
    session.add(comment)
    session.add(IssueReportComment(report_id=row.id, own=False, author=row.target_name, body=comment.body, files=[], created_at=now))
    row.updated_at = now
    await session.commit()
    publish(row.project_id)
    publish(issue.project_id)


async def close(session: AsyncSession, issue: Issue, source: IssueSource, *, fixed: bool, text: str = "", author: str = "") -> None:
    if text.strip():
        await issue_service.reply(session, issue, text, author=author)
    elif not fixed and await _report_of(session, issue) is not None:
        raise ServiceError(f"Say in the comment why it is not fixed: {source.name} hears it.", 422)
    await _close(session, issue, "fixed" if fixed else "declined")
    publish(issue.project_id)


async def close_by_person(session: AsyncSession, issue: Issue, *, fixed: bool, text: str, author: str) -> None:
    source = await session.get(IssueSource, issue.source_id)
    if source is None or source.kind != KIND:
        raise ServiceError("Only a linked project's issue is closed here; another one is closed at its source.", 409)
    await issue_service.close(session, issue, reason="completed" if fixed else "not_planned", text=text, author=author)


async def _close(session: AsyncSession, issue: Issue, closed_as: str) -> None:
    issue.state, issue.closed_as, issue.attention_since = "closed", closed_as, None
    issue.delivered_at = issue.delivered_at or utcnow()
    await session.commit()
    await tell_state(session, issue)


async def follow(session: AsyncSession, issue: Issue, task: Task) -> None:
    """The linked ticket's status: done closes the issue as fixed, reopened opens it again."""
    before, issue.task_status = issue.task_status, task.status
    if task.status == TaskStatus.DONE and issue.state == "open":
        await _close(session, issue, "fixed")
    else:
        if before == TaskStatus.DONE and task.status != TaskStatus.DONE and issue.closed_as == "fixed":
            issue.state, issue.closed_as = "open", ""
        await session.commit()
        await tell_state(session, issue)
    publish(issue.project_id)


async def tickets_gone(session: AsyncSession) -> int:
    """Issues whose linked ticket was deleted: open ones are pending again. Returns how many."""
    gone = list(await session.scalars(select(Issue).join(IssueSource, IssueSource.id == Issue.source_id).where(IssueSource.kind == KIND, Issue.task_id.is_(None), Issue.task_status != "")))
    for issue in gone:
        issue.task_status = ""
        if issue.state == "open":
            issue_service.require_attention(issue)
        await session.commit()
        await tell_state(session, issue)
        publish(issue.project_id)
    return len(gone)


async def removed(session: AsyncSession, issue: Issue) -> int | None:
    """A person removes the issue there: an open report ends without a fix. Returns the reporting project."""
    row = await _report_of(session, issue)
    if row is None:
        return None
    if row.state not in CLOSED:
        session.add(IssueReportComment(report_id=row.id, own=False, author=row.target_name, body=REMOVED, files=[], delivered_at=utcnow()))
        await _set_state(session, row, "declined")
    return row.project_id


# --- the reporter's manager (orchestration/issues.py) -------------------------------------------------------------


@dataclass
class Told:
    report: IssueReport
    answers: list[IssueReportComment]

    @property
    def wakes(self) -> bool:
        return bool(self.answers) or self.report.news in CLOSED


async def untold(session: AsyncSession) -> dict[int, list[Told]]:
    """Per project: its reports with an answer or an end its manager was not told of yet."""
    answers: dict[int, list[IssueReportComment]] = {}
    for c in await session.scalars(select(IssueReportComment).where(IssueReportComment.own.is_(False), IssueReportComment.delivered_at.is_(None)).order_by(IssueReportComment.id)):
        answers.setdefault(c.report_id, []).append(c)
    out: dict[int, list[Told]] = {}
    for row in await session.scalars(select(IssueReport).where(or_(IssueReport.news != "", IssueReport.id.in_(list(answers)))).order_by(IssueReport.id)):
        out.setdefault(row.project_id, []).append(Told(row, answers.get(row.id, [])))
    return out


def note(told: Sequence[Told], tickets: dict[int, int]) -> str:
    """Never a text: those are the other project's words."""
    lines = []
    for t in told[:10]:
        r = t.report
        what = [WORDS[r.news]] if r.news else []
        what += [f"{len(t.answers)} new {'answer' if len(t.answers) == 1 else 'answers'}"] if t.answers else []
        waits = f" (blocks #{tickets[r.task_id]})" if r.task_id in tickets else ""
        lines.append(f"- {number(r)} {r.target_name}: {truncate(r.title, 100)}: {', '.join(what)}{waits}")
    more = f"\n(+{len(told) - 10} more: list_reports)" if len(told) > 10 else ""
    return "Your reports to linked projects:\n" + "\n".join(lines) + more + "\nlist_reports with ids shows the answers; comment_report answers, or opens it again (not_fixed) if a check shows it is not fixed."


async def mark_told(session: AsyncSession, told: Sequence[Told]) -> None:
    now = utcnow()
    for t in told:
        for c in t.answers:
            c.delivered_at = now
        await session.execute(update(IssueReport).where(IssueReport.id == t.report.id, IssueReport.news == t.report.news).values(news="", updated_at=IssueReport.updated_at).execution_options(synchronize_session=False))
        await session.refresh(t.report)
    await session.commit()
