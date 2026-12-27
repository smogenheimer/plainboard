"""Landings: finished branches that PlainBoard brings to the base branch (the merge_when_green tool).

A check run is the slowest step of most work, and agents start one for every small change if they
are left to it. So they don't start any. An agent pushes its branch, hands it over and is done.
PlainBoard merges all branches that are ready into one train and has it checked once; one train at a
time per repository, so the number of check runs follows the clock and not the number of changes.
The watcher (orchestration/landing.py) does this without any model.

A repository can also land first and check after (``repository.land_first``): everything that is
ready is merged into the base branch at once, the checks run on the base branch afterwards, and a
failure is repaired there by one assignment. Nothing waits for a check run then, and a failure
takes nothing back; the price is a base branch that is red for a while. With a minimum interval
(``repository.check_interval_minutes``) the run waits as a train of its own (``TrainStatus.WAITING``). While it is red, only its
repair lands (``red_base``), for a limited time.

Every repository whose base branch has checks PlainBoard can read is also watched where nothing lands
first: after each landing and whenever its base branch moves (a merge past PlainBoard, a push), the
checks of the new head are looked at, as a train without branches (``Train.size`` 0, ``direct``).
A red result is repaired like one of a batch that landed first: the same red phase, repairs, hold
and escalation. Until the base branch is green again the manager is reminded now and then.

How a train is checked depends on the repository:
- its check command (``repository.check_command``): PlainBoard runs it on the merged branches and
  pushes to the base branch if it succeeds. Plain git, any host.
- no command, but on GitHub with the general token: a pull request for the merged branches, whose
  checks decide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from plainboard_protocol import RepoSpec
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Assignment, AssignmentStatus, Decision, DecisionStatus, Landing, LandingStatus, Repository, Task, Train, TrainStatus, utcnow
from .util import truncate
from . import repositories as repo_service

GITHUB_URL = re.compile(r"github\.com[:/]+([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")
MAX_FAILED_ROUNDS = 3  # after this many, the author stops getting it back and the manager decides
MAX_TRAIN = 12  # branches on one train, while trains pass
SIZE_WINDOW = 8  # trains whose results decide the size of the next one
MAX_BATCH = 30  # branches merged in one go where they land before their checks
# A repair of a red base branch that was cancelled is not ordered again for this many red batches: whoever
# cancelled it has the repair in hand. After them it is ordered again, so the branch does not stay red for good.
LEFT_ALONE_BATCHES = 4
# While a base branch is red, only its repair lands: the next check run then says whether the repair worked,
# and what fails belongs to one batch. At most this long from the first red check run, then everything lands
# again as it is: waiting for a repair that does not come must not stop the work.
RED_HOLD_SECONDS = 45 * 60
# While an author resolves a conflict, branches that change the same files wait, at most this long.
# Seen in production: a branch came back seven times in an hour, because each time its author had
# merged the lock file, another branch that changed the lock file had landed in between. Waiting
# costs no turn; resolving the same conflict again does.
CONFLICT_HOLD_SECONDS = 20 * 60
BASE_CHECK_MAX_SECONDS = 3600  # checks of the base branch that take longer are not waited for
# Checks that cannot be read at all (the host answers with an error, e.g. a token without read access to
# checks): a short failure is waited out, after this the batch counts as unchecked and landing goes on.
UNREADABLE_GRACE_SECONDS = 600
ACTIVE = (LandingStatus.WAITING, LandingStatus.TRAIN, LandingStatus.BACK)
# Held branches (#96): a message to the author after the hand-over (MESSAGE), or the manager by hand (MANAGER).
# NEXT: released by a new hand-over while on a train that has the commit from before: it lands with the next one.
# REVIEW: a risky branch waits for its area review (#29, services/reviews.py).
MESSAGE, MANAGER, NEXT, REVIEW = "message", "manager", "next", "review"
HELD = (MESSAGE, MANAGER, REVIEW)
HOLD_TELL_SECONDS = 2 * 3600  # held for a message this long without an answer: the manager hears it
RUNNING_TRAINS = (TrainStatus.CHECKING, TrainStatus.BLOCKED)
COMMAND, GITHUB = "command", "github"
UNCHECKED = "none"  # a batch of a repository that has no checks PlainBoard could look at


def github_slug(repo: Repository) -> str | None:
    """owner/name if the repository is on GitHub and reached with the general token (what gh uses)."""
    found = GITHUB_URL.search(repo.url.strip())
    return f"{found.group(1)}/{found.group(2)}" if found and repo.auth == "default" else None


def mode(repo: Repository) -> str | None:
    """How this repository's trains are checked; None if PlainBoard cannot land its branches."""
    if repo.check_command.strip():
        return COMMAND
    return GITHUB if github_slug(repo) else None


def can_land(repo: Repository) -> bool:
    """Whether PlainBoard brings this repository's branches to the base branch. Landing first needs
    nothing but git; landing after the checks needs checks it can look at."""
    return repo.land_first or mode(repo) is not None


UNAVAILABLE = (
    "PlainBoard cannot land branches of {name}: it has no check command and is not on GitHub with the general token. "
    "Open a merge request yourself and name it in your report. (The manager can set a check command with update_repository.)"
)


def train_key(repo: Repository) -> str:
    """Names the runner's own clone of the repository."""
    return f"p{repo.project_id}-r{repo.id}"


def remote(repo: Repository) -> RepoSpec:
    (spec,) = repo_service.specs([repo])
    return spec


async def find(session: AsyncSession, repository_id: int, branch: str) -> Landing | None:
    q = select(Landing).where(Landing.repository_id == repository_id, Landing.branch == branch).order_by(Landing.id.desc()).limit(1)
    return await session.scalar(q)


def held(landing: Landing) -> bool:
    """Whether it must not land now (see HELD)."""
    return landing.hold in HELD


def hold(landing: Landing, kind: str, reason: str, now: datetime) -> None:
    landing.hold, landing.held_at, landing.hold_reason, landing.hold_told_at = kind, now, truncate(reason, 300), None


def release(landing: Landing) -> None:
    """No longer held. On a train with the commit it was held with, it lands with that train."""
    landing.hold, landing.held_at, landing.hold_reason, landing.hold_told_at = "", None, "", None


def repaired(landing: Landing, head_sha: str) -> bool:
    """Whether a branch held after findings of its area review (#29) comes with another commit than the reviewed one."""
    review = landing.review or {}
    return review.get("state") == "findings" and bool(head_sha) and head_sha != review.get("head")


async def hold_for_message(session: AsyncSession, agent_id: int, text: str, reason: str, now: datetime) -> list[Landing]:
    """Someone wrote to an agent while branches it handed over have not landed: they may be about to
    change (#95: a correction arrived after the hand-over). Those branches are held until the agent
    has read the message and hands them over again or confirms them. A message that names tickets
    (#<number>) holds only the branches of those tickets, and none if it has none of them (#106: a
    message about other work must not stop finished branches). A message that names no ticket holds
    all of them. A branch the manager holds stays held by the manager."""
    mine = list(await session.scalars(select(Landing).where(Landing.agent_id == agent_id, Landing.status.in_(ACTIVE), Landing.hold.not_in((MANAGER, REVIEW))).order_by(Landing.id)))
    named = {int(n) for n in re.findall(r"#(\d+)", text)}
    if mine and named:
        numbers = dict((await session.execute(select(Task.id, Task.number).where(Task.id.in_([m.task_id for m in mine if m.task_id])))).all())
        mine = [m for m in mine if numbers.get(m.task_id or 0) in named]
    from contextlib import AsyncExitStack

    from . import reviews as review_service  # it imports this module

    async with AsyncExitStack() as locked:  # behind the lock the watcher checks a branch with before it lands it
        for landing in mine:
            await locked.enter_async_context(review_service.lock(landing.id))
        for landing in mine:
            await session.refresh(landing)
        mine = [m for m in mine if m.status in ACTIVE and m.hold not in (MANAGER, REVIEW)]
        for landing in mine:
            hold(landing, MESSAGE, reason, now)
        if mine:
            await session.commit()
    return mine


async def held_long(session: AsyncSession, now: datetime, project_id: int | None = None) -> list[Landing]:
    """Branches held for a message for HOLD_TELL_SECONDS or more: their author has neither handed them over again nor confirmed them."""
    q = select(Landing).where(Landing.hold == MESSAGE, Landing.status.in_(ACTIVE), Landing.held_at <= now - timedelta(seconds=HOLD_TELL_SECONDS))
    if project_id is not None:
        q = q.where(Landing.project_id == project_id)
    return list(await session.scalars(q.order_by(Landing.id)))


async def hand_over(
    session: AsyncSession, repo: Repository, branch: str, head_sha: str, *, agent_id: int, task_id: int | None, fresh_start: bool, assignment_id: int | None = None,
    releases: bool = False, area: Any = None,
) -> tuple[Landing, list]:
    """Put a branch on the list for the next train. ``fresh_start`` (the manager hands it over, or
    it comes with new commits after it had landed) forgets its failed rounds. ``releases``: a hold
    ends with this hand-over (see ``held``); on a train with another commit, it lands with the next one.
    ``area`` (reviews.Area): its area review (#29) is decided behind the branch's review lock, from its state there
    (reviews.plan), and a round holds it in the same step, so it is never ready without it. Returns the branch and the
    reviewers of a round that starts."""
    from . import reviews as review_service  # it imports this module

    landing = await find(session, repo.id, branch)
    if landing is None:
        return await _hand_over(session, repo, branch, head_sha, None, agent_id, task_id, fresh_start, assignment_id, releases, area)
    async with review_service.lock(landing.id):  # a verdict that comes in meanwhile reads this commit, or this hand-over reads it
        await session.refresh(landing)
        return await _hand_over(session, repo, branch, head_sha, landing, agent_id, task_id, fresh_start, assignment_id, releases, area)


async def _hand_over(
    session: AsyncSession, repo: Repository, branch: str, head_sha: str, landing: Landing | None, agent_id: int, task_id: int | None, fresh_start: bool,
    assignment_id: int | None, releases: bool, area: Any,
) -> tuple[Landing, list]:
    from . import reviews as review_service  # it imports this module

    known = landing if landing is not None and landing.status != LandingStatus.MERGED else None  # landed: handed over anew
    picked, review, upcoming = await review_service.plan(session, known, head_sha, area) if area is not None else ([], None, None)
    # A held branch on a train keeps the commit that train checks (head_sha): released with another one, it
    # must not land with that train.
    checked = landing.head_sha if landing is not None and landing.status == LandingStatus.TRAIN and landing.hold else None
    if landing is not None and landing.hold in HELD and landing.hold != REVIEW and releases:  # a review ends with its verdict
        release(landing)
        if checked is not None and checked != head_sha:
            landing.hold = NEXT
    elif landing is not None and landing.hold == REVIEW and repaired(landing, head_sha):
        release(landing)  # its findings' repair: it lands after its checks, a second round only if asked for
    if landing is None or landing.status == LandingStatus.MERGED:
        landing = Landing(project_id=repo.project_id, repository_id=repo.id, branch=branch)
        session.add(landing)
    elif fresh_start:
        landing.failures, landing.failed_sha = 0, ""
    if landing.agent_id is None or not fresh_start:
        landing.agent_id = agent_id  # a manager that hands over someone's branch again does not become its author
    landing.head_sha, landing.assignment_id = checked or head_sha, assignment_id
    if not (landing.title or "").startswith(f"{branch} carrying "):
        landing.title = branch[:300]
    landing.task_id = task_id or landing.task_id
    landing.carried_by = None  # handed over on its own again
    # On a train already: its result decides. Being repaired: it goes on when the repair is finished,
    # together with the branches it failed with.
    if landing.status not in (LandingStatus.TRAIN, LandingStatus.BACK):
        landing.status, landing.train_id, landing.group_no = LandingStatus.WAITING, None, None
    if review is not None:
        review_service.hold(landing, review, utcnow())
    elif upcoming is not None:
        landing.review = review_service.upcoming(landing.review, upcoming, head_sha)
    await session.commit()
    return landing, picked


async def running_train(session: AsyncSession, repository_id: int, direct: bool | None = None) -> Train | None:
    """``direct``: only a look at the base branch (True), or only a train of branches (False)."""
    q = select(Train).where(Train.repository_id == repository_id, Train.status.in_(RUNNING_TRAINS))
    if direct is not None:
        q = q.where(Train.direct.is_(direct))
    return await session.scalar(q.order_by(Train.id.desc()).limit(1))


async def waiting_run(session: AsyncSession, repository_id: int) -> Train | None:
    """What landed first and waits for its check run (``check_due``). At most one per repository: what lands meanwhile joins it."""
    q = select(Train).where(Train.repository_id == repository_id, Train.status == TrainStatus.WAITING)
    return await session.scalar(q.order_by(Train.id.desc()).limit(1))


async def check_due(session: AsyncSession, repo: Repository, assignment_ids: set[int | None]) -> datetime | None:
    """The earliest start of the check run for what landed first (handed over in these assignments): the start of the last
    one plus the repository's minimum interval. None: at once, because it has no interval, its base branch is
    red, or a repair of the base branch is among what landed. Read anew each time, so a changed setting counts at once."""
    if not repo.land_first or not repo.check_interval_minutes or mode(repo) != COMMAND:
        return None
    ran = (Train.repository_id == repo.id, Train.direct, Train.mode == COMMAND, Train.status != TrainStatus.WAITING)
    last = await session.scalar(select(func.max(Train.created_at)).where(*ran))
    if last is None or await red_now(session, repo.id) is not None:
        return None
    repairs = select(Assignment.id).join(Train, Train.id == Assignment.train_id).where(Assignment.id.in_([a for a in assignment_ids if a]), Train.direct)
    if await session.scalar(repairs.limit(1)):
        return None
    return last + timedelta(minutes=repo.check_interval_minutes)


async def waiting_due(session: AsyncSession, repo: Repository, train: Train) -> datetime | None:
    """``check_due`` for a run that waits, with everything that landed for it."""
    return await check_due(session, repo, set(await session.scalars(select(Landing.assignment_id).where(Landing.train_id == train.id))))


def is_guard(train: Train) -> bool:
    """A look at the checks of the base branch's head with no branches of its own (see the module doc)."""
    return train.direct and train.size == 0


def stuck(train: Train) -> bool:
    """A train of branches that does not go on by itself: it passed but could not be merged, or the git host
    cannot be read for long (the manager was told, ``UNREADABLE_GRACE_SECONDS``). Its branches are not "being
    checked": one of them can be taken off the list (#50)."""
    return not train.direct and train.status in RUNNING_TRAINS and (train.status == TrainStatus.BLOCKED or train.escalated)


async def take_off(session: AsyncSession, train: Train, landing: Landing) -> str:
    """Take a branch off a train that does not go on (``stuck``) and close it; what became of the train, for the
    manager. The train's head still holds the branch's commits, so it must not land as it is:

    - on GitHub the train is blocked. PlainBoard never merges a blocked train; it ends when someone merges its
      pull request by hand (if those commits may land after all) or closes it.
    - a train checked by a command has no pull request to do that with. It is given up, and the branches left
      on it go on the next train, which is assembled without the one taken off.
    """
    from . import decisions as decision_service  # it imports this module

    landing.status, landing.train_id, landing.group_no = LandingStatus.CLOSED, None, None
    if train.mode == GITHUB:
        train.status = TrainStatus.BLOCKED
        await session.commit()
        return f"Its train's pull request #{train.number} still contains its commits, so PlainBoard does not merge it any more: merge it by hand if they may land, or close it."
    # An open review of it: the next train asks anew. An older train's one request does not carry the train,
    # the train points at it (as the watcher reads them, ``landing._reviews``).
    asked = or_(Decision.train_id == train.id, Decision.id == train.review_decision_id)
    for decision in list(await session.scalars(select(Decision).where(asked, Decision.status == DecisionStatus.OPEN))):
        await decision_service.withdraw(session, decision)
    train.status, train.finished_at = TrainStatus.ABORTED, train.finished_at or utcnow()
    for member in await members(session, train):
        member.status, member.train_id = LandingStatus.WAITING, None
        if member.hold == NEXT:
            release(member)
    await session.commit()
    return "Its train was given up: its head contained the branch's commits. The other branches on it leave again with the next train."


async def members(session: AsyncSession, train: Train) -> list[Landing]:
    q = select(Landing).where(Landing.train_id == train.id, Landing.status == LandingStatus.TRAIN).order_by(Landing.id)
    return list((await session.scalars(q)).all())


async def active_for_project(session: AsyncSession, project_id: int) -> list[Landing]:
    q = select(Landing).where(Landing.project_id == project_id, Landing.status.in_(ACTIVE)).order_by(Landing.id)
    return list((await session.scalars(q)).all())


async def train_size(session: AsyncSession, repository_id: int) -> int:
    """How many branches the next train takes. One branch that fails takes its whole train with it,
    so a big train only pays while nearly every branch passes: of n branches that each fail with
    probability p, n * (1 - p) ** n land per check run. p is measured on the trains of new branches
    that ran lately (every failed one had at least one such branch), and the size is the n that
    lands most. No failures: as many as fit."""
    lately = select(Train).where(
        Train.repository_id == repository_id, Train.group_no.is_(None), Train.direct.is_(False), Train.size > 0, Train.status.in_((TrainStatus.LANDED, TrainStatus.FAILED))
    )
    trains = list(await session.scalars(lately.order_by(Train.id.desc()).limit(SIZE_WINDOW)))
    failed = sum(t.status == TrainStatus.FAILED for t in trains)
    if not failed:
        return MAX_TRAIN
    p = min(failed / sum(t.size for t in trains), 0.9)
    return max(2, max(range(1, MAX_TRAIN + 1), key=lambda n: n * (1 - p) ** n))


async def carry(session: AsyncSession, carrier: Landing, train_id: int) -> list[Landing]:
    """The repair of a failed train handed over a branch of its own instead of one of the train's:
    that branch carries them. They are no longer landed on their own, so nothing is checked again
    unchanged and nobody is told that the repair changed nothing. Returns what it carries."""
    train = await session.get(Train, train_id)
    if train is None or train.direct or carrier.train_id == train_id:
        return []
    group = list(await session.scalars(select(Landing).where(Landing.train_id == train_id, Landing.status == LandingStatus.BACK, Landing.id != carrier.id).order_by(Landing.id)))
    if not group:
        return []
    numbers = dict((await session.execute(select(Task.id, Task.number).where(Task.id.in_([m.task_id for m in group if m.task_id])))).all())
    for member in group:
        member.status, member.group_no, member.carried_by = LandingStatus.CLOSED, None, carrier.id
    # What a member carried itself goes with it.
    await session.execute(update(Landing).where(Landing.carried_by.in_([m.id for m in group])).values(carried_by=carrier.id))
    listed = ", ".join(m.branch + (f" (#{numbers[m.task_id]})" if m.task_id in numbers else "") for m in group)
    carrier.title = truncate(f"{carrier.branch} carrying {listed}", 300)
    await session.commit()
    return group


@dataclass
class RedBase:
    """A base branch that fails its checks with what landed, while finished branches wait for its repair."""

    train: Train  # the latest batch whose checks failed
    since: datetime  # when the first check run of this red phase ended
    until: datetime  # from then on everything lands again
    repairs: list[Assignment]  # ordered for it and not cancelled, newest first
    streak: list[Train] = field(default_factory=list)  # the failed batches of this red phase, newest first


async def _last_result(session: AsyncSession, repository_id: int) -> Train | None:
    """The latest batch that landed before its checks and has a result."""
    done = Train.status.in_((TrainStatus.FAILED, TrainStatus.LANDED))
    return await session.scalar(select(Train).where(Train.repository_id == repository_id, Train.direct, done).order_by(Train.id.desc()).limit(1))


async def red_now(session: AsyncSession, repository_id: int) -> RedBase | None:
    """Set while the base branch of this repository is red: its latest checks failed. However long ago."""
    last = await _last_result(session, repository_id)
    if last is None or last.status != TrainStatus.FAILED:
        return None
    streak = [last, *await red_streak(session, last)]
    since = streak[-1].finished_at or streak[-1].created_at
    ordered = select(Assignment).where(Assignment.train_id.in_([t.id for t in streak]), Assignment.status != AssignmentStatus.CANCELLED)
    return RedBase(last, since, since + timedelta(seconds=RED_HOLD_SECONDS), list(await session.scalars(ordered.order_by(Assignment.id.desc()))), streak)


async def red_base(session: AsyncSession, repository_id: int, now: datetime) -> RedBase | None:
    """Set while finished branches wait for the repair of this repository's base branch (RED_HOLD_SECONDS)."""
    red = await red_now(session, repository_id)
    return red if red is not None and now < red.until else None


async def red_repositories(session: AsyncSession, project_id: int) -> list[Repository]:
    """The project's repositories whose base branch is red now."""
    return [repo for repo in await session.scalars(select(Repository).where(Repository.project_id == project_id).order_by(Repository.id)) if await red_now(session, repo.id)]


async def checks_unreadable(session: AsyncSession, train: Train) -> bool:
    """Whether the batch before this one was given up because its checks could not be read: this one is then
    not waited for either, and nobody is told a second time."""
    before = select(Train).where(Train.repository_id == train.repository_id, Train.direct, Train.id < train.id).order_by(Train.id.desc()).limit(1)
    last = await session.scalar(before)
    return last is not None and last.status == TrainStatus.ABORTED and last.escalated


async def latest_red(session: AsyncSession, project_id: int) -> Train | None:
    """The batch a repair of a base branch is for: the latest one that failed, of a base branch that is red now."""
    found: Train | None = None
    for repository_id in list(await session.scalars(select(Repository.id).where(Repository.project_id == project_id))):
        last = await _last_result(session, repository_id)
        if last is not None and last.status == TrainStatus.FAILED and (found is None or last.id > found.id):
            found = last
    return found


async def red_streak(session: AsyncSession, train: Train) -> list[Train]:
    """The batches right before this one whose checks failed on the base branch, newest first: how
    long the base branch has been red. One without a result does not end it."""
    earlier = select(Train).where(Train.repository_id == train.repository_id, Train.direct, Train.id < train.id).order_by(Train.id.desc()).limit(30)
    streak = []
    for other in await session.scalars(earlier):
        if other.status == TrainStatus.LANDED:
            break
        if other.status == TrainStatus.FAILED:
            streak.append(other)
    return streak


async def next_group(session: AsyncSession, repository_id: int) -> int:
    """A number above every group used so far, for the branches of a train that failed together."""
    used = [
        await session.scalar(select(func.max(Landing.group_no)).where(Landing.repository_id == repository_id)) or 0,
        await session.scalar(select(func.max(Train.group_no)).where(Train.repository_id == repository_id)) or 0,
    ]
    return max(used) + 1


@dataclass(frozen=True)
class Busy:
    """The files in which authors resolve conflicts of this repository's branches right now."""

    files: tuple[str, ...] = ()
    key: tuple = ()  # changes when one of them is back, gives up, or another one starts


async def busy(session: AsyncSession, repository_id: int, now: datetime) -> Busy:
    since = now - timedelta(seconds=CONFLICT_HOLD_SECONDS)
    q = select(Landing).where(Landing.repository_id == repository_id, Landing.status == LandingStatus.BACK, Landing.conflict_at.is_not(None), Landing.conflict_at > since)
    resolving = [landing for landing in await session.scalars(q.order_by(Landing.id)) if landing.conflict_files]
    files = tuple(sorted({name for landing in resolving for name in landing.conflict_files}))
    return Busy(files, tuple((landing.id, landing.conflict_at.isoformat()) for landing in resolving))


async def land_without_approval(session: AsyncSession, train_id: int, by: str) -> Train:
    """Let a train that waits for its required approvers (#28) land without them: the user's call, like approving a review."""
    from .errors import NotFound, ServiceError

    train = await session.get(Train, train_id)
    if train is None:
        raise NotFound("Train not found")
    if train.status != TrainStatus.CHECKING or train.approval_waits is None:
        raise ServiceError("This train does not wait for an approval (any more).", 409)
    train.approval_skipped_by = truncate(by or "the user", 200)
    await session.commit()
    return train
