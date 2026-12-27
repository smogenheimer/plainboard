"""Optional workflow_run deliveries on signed GitHub and Gitea issue sources.

The caller checked the signature. Workflow and branch names can still come from an outsider's fork: they are kept
short, and services/signals.py shows them as code. Links are built from the source's own repository, never taken over."""

from __future__ import annotations

import json
import re
import unicodedata

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Issue, IssueSource, Signal
from . import issues, signals

MAX_OPEN = 100  # open signals per source; the runs after that count up one signal
RUN_URL = re.compile(r"/actions/runs/([0-9]{1,18})/?$")


def _label(value: object) -> str:
    """One short line without control characters and backticks (it goes into code spans)."""
    if not isinstance(value, str):
        return ""
    line = " ".join(value[:1000].replace("`", "'").split())
    return "".join(c for c in line if not unicodedata.category(c).startswith("C"))[:80]


def _url(source: IssueSource, run: dict) -> str:
    """The run's page. Gitea up to 1.25 has the run's number in its address, later ones the id: its own link tells."""
    number = run["id"]
    if source.kind == "gitea" and isinstance(link := run.get("html_url"), str) and (found := RUN_URL.search(link)):
        number = int(found[1])
    return f"{source.base_url or 'https://github.com'}/{source.repo}/actions/runs/{number}"


async def _dedupe_key(session: AsyncSession, source: IssueSource, run_id: int) -> tuple[str, bool]:
    """The signal this run belongs to, and whether it is the one for all runs beyond MAX_OPEN."""
    prefix = f"workflow-run:{source.id}:"
    mine = (Signal.project_id == source.project_id, Signal.pipeline, Signal.dedupe_key.startswith(prefix, autoescape=True))
    if await session.scalar(select(Signal.id).where(*mine, Signal.dedupe_key == f"{prefix}{run_id}").limit(1)):
        return f"{prefix}{run_id}", False
    full = (await session.scalar(select(func.count(Signal.id)).where(*mine)) or 0) >= MAX_OPEN
    return (f"{prefix}more", True) if full else (f"{prefix}{run_id}", False)


async def receive(session: AsyncSession, source: IssueSource, body: bytes) -> None:
    """Report a failed run, leaving checks already covered by a PR on that PR."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return
    if not isinstance(payload, dict) or payload.get("action") != "completed":
        return
    repo, run = payload.get("repository"), payload.get("workflow_run")
    if not isinstance(repo, dict) or not isinstance(repo.get("full_name"), str) or repo["full_name"].casefold() != source.repo.casefold():
        return
    if not isinstance(run, dict) or run.get("status") != "completed" or run.get("conclusion") not in ("failure", "timed_out", "startup_failure"):
        return
    run_id = run.get("id")
    if type(run_id) is not int or run_id <= 0:
        return
    if source.kind == "gitea" and source.base_url not in await issues.trusted_bases(session):
        return

    # By commit: runs of forks (GitHub) and of Gitea name no pull request. An open one that is not synced yet, or
    # whose checks of this commit were not read yet, does not show the failure.
    sha = _label(run.get("head_sha"))
    if source.pulls and sha:
        known = await session.scalars(select(Issue.pull).where(
            Issue.source_id == source.id, Issue.kind == "pull", Issue.state == "open", Issue.pull["sha"].as_string() == sha,
        ))  # fmt: skip
        if any(pr.get("checks_sha") == sha and pr.get("checks") == "failure" for pr in known):
            return

    workflow = payload.get("workflow")
    name = _label(run.get("name")) or (_label(workflow.get("name")) if isinstance(workflow, dict) else "") or "Workflow"
    branch = _label(run.get("head_branch"))
    commit = f" at `{sha[:12]}`" if re.fullmatch("[a-fA-F0-9]{7,64}", sha) else ""
    dedupe_key, more = await _dedupe_key(session, source, run_id)
    title = f"{source.repo} · more failed workflow runs" if more else f"{source.repo} · {name} failed" + (f" on {branch}" if branch else "")
    await signals.add(session, source.project_id, signals.SignalIn(
        title=title, text=f"[Open {'the latest' if more else 'the'} run]({_url(source, run)}){commit} ({run['conclusion']})",
        source=f"{source.kind}:{source.repo}", category="pipeline", severity="error",
        dedupe_key=dedupe_key,
    ), pipeline=True)  # fmt: skip
