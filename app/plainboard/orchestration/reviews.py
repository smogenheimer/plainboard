"""Area reviews of risky branches (#29, services/reviews.py): the reviewers' assignments, their verdicts, the repair."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Agent, Assignment, AssignmentStatus, Landing, LandingStatus, Project, Repository, Task, utcnow
from ..services import flow_log
from ..services import landings as landing_service
from ..services import reviews as review_service
from ..services.util import truncate
from . import inbox, prompts
from .run_manager import RunManager

FINDINGS_CHARS = 6000  # of one reviewer's findings, in the repair
UNDELEGATED_SECONDS = 600  # held for its review this long with a reviewer's assignment never made: the manager hears it
_lock = review_service.lock  # one change of a branch's review or head at a time (hand-overs take it too)


async def start(s: AsyncSession, runs: RunManager, project: Project, repo: Repository, landing: Landing, picked: list[tuple[Agent, list[str], str]]) -> list[str]:
    """Give each reviewer of the round the branch is held for (landings.hand_over, reviews.opened) one assignment with the diff
    and the ticket. Returns their names."""
    author = await s.get(Agent, landing.agent_id) if landing.agent_id else None
    ticket = await s.get(Task, landing.task_id) if landing.task_id else None
    review = dict(landing.review or {})
    round_no, why = int(review.get("round", 1)), review.get("why", "")
    base, head = repo.default_branch or "HEAD", review.get("head") or f"origin/{landing.branch}"  # the commit the verdicts are on
    for agent, files, reason in picked:
        instructions = prompts.area_review_instructions(repo.name, landing.branch, base, head, author.name if author else "its author", reason, files, round_no)
        assignment = await runs.delegate(s, None, agent, truncate(f"Review {landing.branch} before it lands", 300), instructions, ticket, source="PlainBoard")
        async with _lock(landing.id):  # each as it is made: one never made (a restart in between) the manager hears of (missed)
            await s.refresh(landing)
            current = dict(landing.review or {})
            if current.get("head") == review.get("head"):
                current["reviewers"] = [{**r, "assignment": assignment.id} if r.get("id") == agent.id else dict(r) for r in current.get("reviewers", [])]
            else:  # another commit's round started meanwhile: this assignment gives no verdict on it
                current["earlier"] = [*current.get("earlier", []), assignment.id]
            landing.review = current
            await s.commit()
    await flow_log.record(
        s, project.id, "landing.review_waits", landing_id=landing.id, task_id=landing.task_id, branch=landing.branch, why=why, round=round_no,
        reviewers=[a.id for a, _, _ in picked], files=sorted({f for _, files, _ in picked for f in files}),
    )  # fmt: skip
    return [a.name for a, _, _ in picked]


async def verdict(
    s: AsyncSession, runs: RunManager, project: Project, repo: Repository, landing: Landing, reviewer: Agent, approve: bool, findings: str, again: bool,
    assignment_id: int | None = None,
) -> str:
    """One reviewer's verdict. When the last one is in: all approved, the branch lands; else all findings go to the
    author as one repair, after which it lands without another round unless a reviewer asked for one. ``assignment_id``:
    the one it comes from; a review assignment of an earlier commit gives none on the current one."""
    async with _lock(landing.id):
        await s.refresh(landing)  # read behind the lock: another verdict or a hand-over may have come in since the tool read it
        if assignment_id is not None and assignment_id in (landing.review or {}).get("earlier", []):
            return f"This assignment reviewed an earlier commit of {landing.branch}: no verdict here. The current one comes as its own assignment. Finish and report."
        text, anew = await _verdict(s, runs, project, repo, landing, reviewer, approve, findings, again)
    if anew:  # after the lock: start takes it for each assignment
        await start(s, runs, project, repo, landing, anew)
    return text


async def _verdict(
    s: AsyncSession, runs: RunManager, project: Project, repo: Repository, landing: Landing, reviewer: Agent, approve: bool, findings: str, again: bool
) -> tuple[str, list[tuple[Agent, list[str], str]]]:
    """The verdict and what it makes of the round, in one commit: a stop in between must not leave a round with every
    verdict in that still waits. Returns the text, and the reviewers of a round to start: approved is the commit they
    reviewed, not another one handed over meanwhile."""
    review = dict(landing.review or {})
    mine = next((r for r in review_service.pending(review) if r.get("id") == reviewer.id), None) if landing.hold == review_service.REVIEW else None
    if mine is None:
        state = review.get("state")
        if state == review_service.SKIPPED:
            return f"{landing.branch} no longer waits for your review: {review.get('by') or 'the owner'} let it land without it. Finish and report.", []
        raise ValueError(f"{landing.branch} does not wait for your review.")
    reviewers = [dict(r) for r in review.get("reviewers", [])]
    for r in reviewers:
        if r.get("id") == reviewer.id:
            r.update(verdict=review_service.APPROVED if approve else review_service.FINDINGS, findings=truncate(findings.strip(), FINDINGS_CHARS), again=bool(again and not approve))
    review = {**review, "reviewers": reviewers}
    landing.review = review

    async def recorded() -> None:
        await s.commit()
        await flow_log.record(s, project.id, "landing.review_verdict", landing_id=landing.id, branch=landing.branch, agent_id=reviewer.id, approve=approve, again=bool(again and not approve))

    if review_service.pending(review):
        await recorded()
        others = ", ".join(r.get("name", "?") for r in review_service.pending(review))
        return f"Your verdict on {landing.branch} is in. It still waits for {others}. Finish and report.", []
    objections = [r for r in reviewers if r.get("verdict") == review_service.FINDINGS]
    if not objections:
        reviewed = review.get("head")
        # Another commit was handed over while the round waited: the same reviewers look at that one, with whom its paths call for.
        moved = bool(reviewed and landing.head_sha and landing.head_sha != reviewed)
        anew = review_service.joined(await review_service.reviewers_of(s, review), await review_service.reviewers_of(s, review, "next")) if moved else []
        if anew:
            review_service.hold(landing, review_service.opened(anew, int(review.get("round", 1)), landing.head_sha, review), utcnow())
            await recorded()
            return f"Your verdict on {landing.branch} is in. Its author handed over another commit meanwhile: it waits for a review of that one. Finish and report.", anew
        landing.hold, landing.held_at, landing.hold_reason, landing.hold_told_at = "", None, "", None
        landing.review = {**review, "state": review_service.APPROVED}
        await recorded()
        runs.wake_landing(repo.id)
        await flow_log.record(s, project.id, "landing.review_approved", landing_id=landing.id, branch=landing.branch)
        return f"Approved: {landing.branch} lands with the next train. Finish and report.", []
    # It stays held until a repaired commit is handed over (landings.hand_over): the reviewed one must not land.
    author = await s.get(Agent, landing.agent_id) if landing.agent_id else None
    # The commit the round reviewed (reviews.opened), not one handed over while it waited: only another one is its repair.
    # A stop before the repair is delegated: the branch waits again (landing._ready) and the manager hears it (missed).
    landing.review = {**review, "state": review_service.FINDINGS, "head": review.get("head") or landing.head_sha or ""}
    landing.hold_reason = truncate(f"waits for the repair by {author.name if author else 'its author'}", 300)
    await recorded()
    asked = any(r.get("again") for r in objections)
    instructions = prompts.review_findings_instructions(landing.branch, [(r.get("name", "?"), r.get("findings") or "(no text)") for r in objections], asked)
    title = f"Repair {landing.branch} after its review"
    from .landing import can_repair, give_back  # it imports this module's callers

    if author is None or not can_repair(author):
        await give_back(s, runs, repo, project, landing, "got findings in its area review", title, instructions, counts=False)
        return f"Your findings on {landing.branch} are in. Its author cannot repair it: the manager decides. Finish and report.", []
    landing.status, landing.train_id, landing.group_no = LandingStatus.BACK, None, None
    await s.commit()
    ticket = await s.get(Task, landing.task_id) if landing.task_id else None
    await runs.delegate(s, None, author, title, instructions, ticket, landing_id=landing.id)
    await flow_log.record(s, project.id, "landing.review_findings", landing_id=landing.id, branch=landing.branch, agent_id=author.id, again=asked)
    return f"Your findings on {landing.branch} went to {author.name} as one repair." + (" You review it again afterwards." if asked else " It lands after that without another review.") + " Finish and report.", []


async def moved(s: AsyncSession, runs: RunManager, project: Project, repo: Repository, landing: Landing, head: str) -> None:
    """A train left the branch out: its head is not the commit it is pinned to (reviews.pins), pushed after it without a
    hand-over (or, after an approval, handed over by the manager). Approved: its reviewers review that one before it lands,
    with each reviewer its paths may call for (they are not read here, as when its diff cannot be read). Else see _pushed."""
    async with _lock(landing.id):
        await s.refresh(landing)
        review = dict(landing.review or {})
        if review.get("state") != review_service.APPROVED:
            if not head or head == landing.head_sha or landing_service.held(landing):
                return
            _pushed(landing, head)
            await s.commit()
        elif review.get("head") == head:
            return
        else:
            picked = await _moved(s, repo, landing, review, head)
    if review.get("state") != review_service.APPROVED:
        await _tell_author(s, runs, project, landing, head)
        return
    await flow_log.record(s, project.id, "landing.review_moved", landing_id=landing.id, branch=landing.branch, head=head, reviewers=[a.id for a, _, _ in picked])
    if picked:
        await start(s, runs, project, repo, landing, picked)


async def _moved(s: AsyncSession, repo: Repository, landing: Landing, review: dict, head: str) -> list[review_service.Picked]:
    """An approved branch with another head: whom it is held for."""
    assignment = await s.get(Assignment, landing.assignment_id) if landing.assignment_id else None
    found = await review_service.candidates(s, repo, landing.agent_id)
    picked = review_service.joined(await review_service.reviewers_of(s, review), review_service.chosen(found, None, bool(assignment and assignment.risky)))
    landing.head_sha = head
    if picked:
        review_service.hold(landing, review_service.opened(picked, int(review.get("round", 1)), head, review), utcnow())
    else:
        landing.review = {**review, "head": head}  # nobody left who reviews it: it lands as any other branch
    await s.commit()
    return picked


def _pushed(landing: Landing, head: str) -> None:
    """A commit pushed after the hand-over of a branch its area review did not bind: what its paths call for was read for the
    handed-over one only. Held until its author hands it over again (that reads them: flow._area_review), as after a message
    (landings.MESSAGE); the manager's release_branch lets it land with this commit."""
    landing.head_sha = head
    landing_service.hold(landing, landing_service.MESSAGE, f"{head[:10]} was pushed after its hand-over", utcnow())


async def _tell_author(s: AsyncSession, runs: RunManager, project: Project, landing: Landing, head: str) -> None:
    from .landing import can_repair, label, tell_manager  # it imports this module's callers

    author = await s.get(Agent, landing.agent_id) if landing.agent_id else None
    await flow_log.record(s, project.id, "landing.pushed_after_hand_over", landing_id=landing.id, branch=landing.branch, head=head, agent_id=landing.agent_id)
    if author is not None and not author.is_manager and can_repair(author):
        await inbox.push(s, author.id, prompts.pushed_after_hand_over(landing.branch, head))
        await runs.request_wake(s, author.id)
        return
    await tell_manager(
        s, runs, project,
        f"{await label(s, landing)}: {head[:10]} was pushed after it was handed over, so it does not land. Hand it over again (merge_when_green) or let it land as it is (release_branch).",
    )  # fmt: skip


async def missed(s: AsyncSession, runs: RunManager, now: datetime | None = None) -> None:
    """A reviewer's assignment that ended without a verdict, or was never made (a restart while the review started):
    the manager hears it once per round."""
    from .landing import label, tell_manager

    now = now or utcnow()
    statuses = (LandingStatus.WAITING, LandingStatus.BACK)
    for landing in list(await s.scalars(select(Landing).where(Landing.hold == review_service.REVIEW, Landing.status.in_(statuses)))):
        async with _lock(landing.id):  # read behind the lock: what it writes must not undo a verdict that came in meanwhile
            await s.refresh(landing)
            review = dict(landing.review or {})
            if landing.hold != review_service.REVIEW or landing.status not in statuses or review.get("told"):
                continue
            if review.get("state") == review_service.FINDINGS:
                await _unrepaired(s, runs, landing, review)
                continue
            ids = [r["assignment"] for r in review_service.pending(review) if r.get("assignment")]
            ended = list(await s.scalars(select(Assignment).where(Assignment.id.in_(ids), Assignment.status.not_in((AssignmentStatus.QUEUED, AssignmentStatus.RUNNING))))) if ids else []
            late = bool(landing.held_at and landing.held_at <= now - timedelta(seconds=UNDELEGATED_SECONDS))
            never = [r.get("name", "?") for r in review_service.pending(review) if not r.get("assignment")] if late else []
            if not ended and not never:
                continue
            landing.review = {**review, "told": True}
            await s.commit()
            project = await s.get(Project, landing.project_id)
            if project is None:
                continue
            names = {a.id: a.name for a in await s.scalars(select(Agent).where(Agent.id.in_([e.agent_id for e in ended])))}
            who = ", ".join([*(f"{names.get(e.agent_id, '?')} (assignment #{e.id}, {e.status})" for e in ended), *(f"{n} (its assignment was never made)" for n in never)])
            await flow_log.record(s, project.id, "landing.review_missed", landing_id=landing.id, branch=landing.branch, assignments=[e.id for e in ended], never=never)
            await tell_manager(
                s, runs, project,
                f"{await label(s, landing)} waits for its area review, but {who} gave no verdict (review_verdict). "
                "Delegate the review to them again (they give it with review_verdict), or the project's owner lets it land anyway in Flow.",
            )  # fmt: skip


async def _unrepaired(s: AsyncSession, runs: RunManager, landing: Landing, review: dict) -> None:
    """Findings, and its repair ended without a repaired commit handed over: the manager hears it once."""
    from .landing import label, open_repair, tell_manager

    if landing.status != LandingStatus.WAITING or await open_repair(s, landing):
        return
    landing.review = {**review, "told": True}
    await s.commit()
    project = await s.get(Project, landing.project_id)
    if project is None:
        return
    await flow_log.record(s, project.id, "landing.review_unrepaired", landing_id=landing.id, branch=landing.branch)
    await tell_manager(
        s, runs, project,
        f"{await label(s, landing)} got findings in its area review, and its repair ended without a repaired commit handed over: it does not land "
        "with the reviewed commit. Delegate the repair again (push a fix, then merge_when_green), or the project's owner lets it land anyway in Flow.",
    )  # fmt: skip
