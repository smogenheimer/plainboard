"""Area reviewers (#29): a risky branch waits for the review of its area's reviewer before it lands.

A member can review an area: path globs (``Agent.reviews``), and of them the ones that make a branch risky
(``Agent.reviews_risky``: auth, migrations, data deletion). A branch is risky when its assignment was delegated as
risky and it touches a reviewer's area, or when it touches a reviewer's risky paths. Its author is never its
reviewer; with no reviewer for what it touches it lands as any other branch.

When a risky branch is handed over and its quick check passed, it is held (``Landing.hold`` "review") and each of
its reviewers gets one assignment with the diff and the ticket. They give their verdict once (review_verdict):
all approve, it lands. Findings: they go to the author as one repair, and the branch lands after it without a
second review unless a reviewer asked for one. The project's owner can let it land without the review.
A verdict is on one commit (``head``): another one, handed over or pushed, is reviewed by the same reviewers and whom its
paths call for before it lands, and a train lands an approved branch only with the approved commit (TrainSpec.reviewed);
with area reviewers, any other branch only with the commit whose paths its hand-over read (pins).
The orchestration (assignments, the repair) is in orchestration/reviews.py.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Agent, Landing, LandingStatus, Repository
from . import repositories as repo_service
from .landings import REVIEW  # Landing.hold while it waits for its review
from .landings import repaired
from .util import truncate

WAITING, APPROVED, FINDINGS, SKIPPED = "waiting", "approved", "findings", "skipped"
CHANGED_MARK = "PLAINBOARD-CHANGED-FILES"
CHANGED_LIMIT = 100  # matched paths read back from the diff, per glob: each reviewer's area keeps its own
CHANGED_LINE = "+ "  # starts a matched path's line in the diff job's output
_SPECIAL = set(".^$+(){}|\\[]")
_locks: dict[int, asyncio.Lock] = {}  # per branch (Landing.id), see lock

Picked = tuple[Agent, list[str], str]  # a reviewer, the paths of its area the commit touches, why it reviews (see chosen)


def lock(landing_id: int) -> asyncio.Lock:
    """One change of a branch's review or head at a time: a verdict and a hand-over that come in together each read
    what the other wrote, so an approval never releases a commit handed over after the one it is on."""
    return _locks.setdefault(landing_id, asyncio.Lock())


def clean(globs: list[str] | None) -> list[str]:
    """Stripped, without a leading "./" or "/", each once."""
    out = []
    for glob in globs or []:
        glob = glob.strip().removeprefix("./").lstrip("/")
        if glob and glob not in out:
            out.append(glob)
    return out


def glob_regex(glob: str) -> str:
    """A path glob as a regular expression that grep -E and Python read alike. ``**`` spans folders, ``*`` and ``?``
    stay within one; a path without wildcards also covers everything below it."""
    glob = glob.strip().strip("/")
    esc = lambda text: "".join("\\" + c if c in _SPECIAL else c for c in text)  # noqa: E731
    if "*" not in glob and "?" not in glob:
        return f"^{esc(glob)}(/.*)?$"
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(.*/)?", i + 3
        elif glob.startswith("/**", i) and i + 3 == len(glob):
            out, i = out + "(/.*)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + esc(glob[i]), i + 1
    return f"^{out}$"


def matches(globs: list[str], files: list[str]) -> list[str]:
    import re

    patterns = [re.compile(glob_regex(g)) for g in globs]
    return [f for f in files if any(p.match(f) for p in patterns)]


async def candidates(session: AsyncSession, repo: Repository, author_id: int | None) -> list[Agent]:
    """The project's area reviewers who may work on this repository, without the author."""
    q = select(Agent).where(Agent.project_id == repo.project_id, Agent.doc_site_id.is_(None)).order_by(Agent.id)
    found = []
    for agent in await session.scalars(q):
        if agent.id == author_id or not (agent.reviews or agent.reviews_risky) or not (agent.enabled or agent.team_pause):
            continue
        if repo_service.accessible(agent, [repo]):
            found.append(agent)
    return found


def needs_diff(reviewers: list[Agent], flagged: bool) -> bool:
    """Whether the branch's changed paths can make it wait for anyone."""
    return any(a.reviews_risky or (flagged and a.reviews) for a in reviewers)


def chosen(reviewers: list[Agent], files: list[str] | None, flagged: bool) -> list[tuple[Agent, list[str], str]]:
    """Who reviews the branch, the paths of their area it touches and why: "paths" (a risky path) or "flag" (delegated
    as risky, touching their area). ``files`` None: its changes could not be read, so each reviewer it could need
    reviews it ("unread"): delegated as risky every reviewer, else each one with risky paths. ``[]``: it touches none."""
    out = []
    for agent in reviewers:
        if files is None:
            if flagged or clean(agent.reviews_risky):
                out.append((agent, [], "unread"))
            continue
        if risky := matches(clean(agent.reviews_risky), files):
            out.append((agent, risky[:20], "paths"))
        elif flagged and (area := matches(clean(agent.reviews) + clean(agent.reviews_risky), files)):
            out.append((agent, area[:20], "flag"))
    return out


def opened(picked: list[Picked], round_no: int, head: str, before: dict[str, Any] | None = None) -> dict[str, Any]:
    """The review of a round that starts: who reviews which paths, and the commit they review (verdicts are on that one).
    ``before``: the review of an earlier commit; its assignments give no verdict on this one (``earlier``)."""
    why = next((w for w in ("paths", "unread") if any(w == reason for _, _, reason in picked)), "flag")
    out = {"state": WAITING, "why": why, "round": round_no, "head": head, "reviewers": [{"id": a.id, "name": a.name, "files": files, "verdict": ""} for a, files, _ in picked]}
    if earlier := assignments(before):
        out["earlier"] = earlier
    return out


def assignments(review: dict[str, Any] | None) -> list[int]:
    """The review assignments of a branch so far: of its current round and of the rounds before."""
    review = review or {}
    return [*review.get("earlier", []), *(r["assignment"] for r in review.get("reviewers", []) if r.get("assignment"))]


def joined(before: list[Picked], fresh: list[Picked]) -> list[Picked]:
    """The reviewers of the commit before (they review the one that replaces it) and whom that one's paths call for, each
    once, with the paths it touches now."""
    now = {a.id: (a, files, why) for a, files, why in fresh}
    return [now.pop(a.id, (a, files, why)) for a, files, why in before] + list(now.values())


async def reviewers_of(session: AsyncSession, review: dict[str, Any] | None, key: str = "reviewers") -> list[Picked]:
    """The reviewers a review names (``key`` "next": those its next commit's paths call for, see plan), as chosen gives them."""
    review = review or {}
    return [(a, r.get("files", []), r.get("why") or review.get("why") or "paths") for r in review.get(key, []) if (a := await session.get(Agent, r.get("id")))]


def approved_head(landing: Landing) -> str:
    """The one commit a branch may land with after its area review approved it; "" if no review binds it."""
    review = landing.review or {}
    return review.get("head") or "" if review.get("state") == APPROVED else ""


async def pins(session: AsyncSession, repo: Repository, landings: list[Landing]) -> dict[str, str]:
    """The one commit each branch may land with (TrainSpec.reviewed): its approved one, and in a repository with area
    reviewers every other branch's handed-over one, whose paths its hand-over read for them. Another one is left out
    (TrainResult.moved, orchestration/reviews.moved)."""
    approved = {p.branch: head for p in landings if (head := approved_head(p))}
    if not await candidates(session, repo, None):
        return approved
    return {**{p.branch: p.head_sha for p in landings if p.head_sha}, **approved}


@dataclass
class Area:
    """What a hand-over found out for its area review before it took the branch's lock: the reviewers who may review the
    branch, whether it was delegated as risky, and whom the paths its commit changes call for (None: not read)."""

    found: list[Agent]
    flagged: bool
    chosen: list[Picked] | None = None


def stays(known: Landing | None, head: str) -> bool:
    """Whether handing over ``head`` leaves the branch's area review as it is, so its paths need not be read. ``known``:
    the branch on the list (not landed)."""
    review = known.review if known else None
    if again(review):
        return not repaired(known, head)  # the commit its findings are on: nothing to review again yet
    if review is None:
        return False  # also on a train or being repaired: the next train lands this commit (pins)
    if review.get("state") in (FINDINGS, SKIPPED):
        return True  # a repair is not reviewed again unless asked for; or the owner let it land without it
    return head in (review.get("head"), review.get("next_head")) or known.status == LandingStatus.TRAIN  # its train lands the approved commit


async def plan(session: AsyncSession, known: Landing | None, head: str, area: Area) -> tuple[list[Picked], dict[str, Any] | None, list[Picked] | None]:
    """What handing over ``head`` makes of the branch's area review, from its state behind the lock: the reviewers of a
    round to start and that round, or, while a round waits for its verdicts on another commit, whom this commit's paths
    call for in addition (they review it with the round's reviewers once the round is over, reviews._verdict)."""
    review = known.review if known else None
    if stays(known, head):
        return [], None, None
    fresh = area.chosen if area.chosen is not None else chosen(area.found, None, area.flagged)
    if second := again(review):
        # The repair: who asked to see it again, and whom the paths it changes call for.
        wanted = {r.get("id"): r.get("files", []) for r in second}
        picked = joined([(a, wanted[a.id], "again") for a in area.found if a.id in wanted], fresh)
        return picked, opened(picked, int(review.get("round", 1)) + 1, head, review) if picked else None, None
    if review is None:
        return fresh, opened(fresh, 1, head) if fresh else None, None
    if review.get("state") == WAITING:
        return [], None, fresh
    # Approved, and another commit comes: its reviewers review that one too, with whom its paths call for.
    picked = joined(await reviewers_of(session, review), fresh)
    return picked, opened(picked, int(review.get("round", 1)), head, review) if picked else None, None


def upcoming(review: dict[str, Any], picked: list[Picked], head: str) -> dict[str, Any]:
    """The waiting review, with whom the commit handed over meanwhile calls for (see plan)."""
    return {**review, "next_head": head, "next": [{"id": a.id, "name": a.name, "files": files, "why": why} for a, files, why in picked]}


def diff_script(folder: str, branch: str, head: str, base: str, globs: list[str]) -> str:
    """Lists the paths the branch changes against where it left its base branch that match one of the globs (from the
    member's clone, like the quick check). Exit 97: the commits could not be read."""
    import shlex

    q = shlex.quote
    base_ref = f"refs/remotes/origin/{base}" if base else "refs/remotes/origin/HEAD"
    # Limited per glob, not overall: many paths in one area must not hide the one path in another reviewer's. And the
    # runner returns only the end of a job's output (its tail): the first match of each glob comes last, right before
    # the closing mark, so every reviewer's area keeps its evidence however many paths come before.
    def matched(limit: int) -> str:
        found = "; ".join(f"printf '%s\\n' \"$files\" | grep -E -e {q(glob_regex(g))} | head -n {limit}" for g in globs)
        return f"{{ {found}; }} | sort -u | sed 's/^/{CHANGED_LINE}/'"

    return "\n".join(
        [
            f"cd {q(folder)} || exit 97",
            f"git fetch -q origin {q(base)} 2>/dev/null" if base else "git fetch -q origin 2>/dev/null",
            f"git cat-file -e {head}^{{commit}} 2>/dev/null || git fetch -q origin {q(branch)} || exit 97",
            f"from=$(git merge-base {q(base_ref)} {head}) || exit 97",
            # -z: each path as it is, not C-quoted (a name with a quote, a backslash or a control character); NUL becomes a line.
            "out=$(mktemp) || exit 97",
            f'git diff -z --name-only "$from" {head} >"$out" || {{ rm -f "$out"; exit 97; }}',
            r'files=$(tr "\000" "\n" <"$out"); rm -f "$out"',
            matched(CHANGED_LIMIT),
            matched(1),
            f"echo {CHANGED_MARK}",
            "exit 0",
        ]
    )


def read_changed(text: str | None) -> list[str] | None:
    """The matched paths from the end of the diff job's output (diff_script); None if it did not get to its end."""
    if not text or CHANGED_MARK not in text:
        return None
    lines = text.rsplit(CHANGED_MARK, 1)[0].splitlines()
    return list(dict.fromkeys(path for line in lines if line.startswith(CHANGED_LINE) and (path := line[len(CHANGED_LINE) :].strip())))


def pending(review: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Reviewers of the open round who have not given their verdict."""
    if not review or review.get("state") != WAITING:
        return []
    return [r for r in review.get("reviewers", []) if not r.get("verdict")]


def waits_for(landing: Landing) -> list[str]:
    """Names of the reviewers a branch waits for, if it does."""
    if landing.hold != REVIEW:
        return []
    return [r.get("name", "?") for r in pending(landing.review)]


def reason(landing: Landing) -> str:
    names = waits_for(landing)
    return f"waits for review by {', '.join(names)}" if names else (landing.hold_reason if landing.hold == REVIEW else "")


def again(review: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Reviewers who gave findings and asked to see the repair again."""
    if not review or review.get("state") != FINDINGS:
        return []
    return [r for r in review.get("reviewers", []) if r.get("verdict") == FINDINGS and r.get("again")]


async def land_anyway(session: AsyncSession, landing_id: int, by: str) -> Landing:
    """The owner lets a branch that waits for its area review land without it (like #28's land anyway)."""
    from .errors import NotFound, ServiceError

    landing = await session.get(Landing, landing_id)
    if landing is None:
        raise NotFound("Branch not found")
    async with lock(landing.id):  # a verdict or a hand-over that comes in meanwhile is not undone
        await session.refresh(landing)
        if landing.hold != REVIEW or landing.status not in (LandingStatus.WAITING, LandingStatus.BACK, LandingStatus.TRAIN):
            raise ServiceError("This branch does not wait for a review (any more).", 409)
        review = dict(landing.review or {})
        review.update(state=SKIPPED, by=truncate(by or "the owner", 200))
        landing.review = review
        landing.hold, landing.held_at, landing.hold_reason, landing.hold_told_at = "", None, "", None
        await session.commit()
    return landing


def hold(landing: Landing, review: dict[str, Any], now: datetime) -> None:
    landing.review = review
    names = ", ".join(r["name"] for r in review["reviewers"])
    landing.hold, landing.held_at, landing.hold_reason, landing.hold_told_at = REVIEW, now, truncate(f"waits for review by {names}", 300), None
