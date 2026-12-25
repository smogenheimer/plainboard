"""Builds agents start in their shell with ``pb-build`` (#303; the command itself: runner build_command.py).

The command asks (api/internal.py) and this answers what it does now: wait, run it right there because it is the
runner's turn, fetch the result files, or end. All else is the queue's (builds.py), which treats these builds like
its others. Two things differ: on the project's runner the command itself runs the build, in the agent's clone, and
a build only lives as long as somebody waits for it. That is a turn or a job (``Build.owner``): once that is over, or
the command was not heard of for ``SILENT_SECONDS``, the build is cancelled.

The command says who it is with a token that names its turn or job, signed, not stored: so it still counts after a
restart of the app, which a job outlives, and ends with that turn or job."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from plainboard_protocol.builds import AgentBuildEnd, AgentBuildIn, AgentBuildOut, BuildState
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..models import ACTIVE_BUILDS, Agent, Build, BuildStatus, Job, JobStatus, Project, Run, RunStatus
from ..security import read_builds_token, sign_builds_token
from ..services import builds as build_service
from ..services import permissions
from ..services import repositories as repo_service
from ..services import secrets as secret_service
from ..services.errors import ServiceError
from .context import workspace_path

if TYPE_CHECKING:
    from .builds import Builds

log = logging.getLogger(__name__)

SILENT_SECONDS = 120.0  # a broken line or a restart is shorter; a killed command is never heard of again
CHUNK = 1024 * 1024
PRIVATE = ("ANTHROPIC_", "CLAUDE_", "OPENAI_", "CODEX_", "GEMINI_", "GOOGLE_", "GH_", "GITHUB_", "GIT_")  # sign-ins and GitHub's access go to no build server


class NotHere(ServiceError):
    """The command runs it itself, without the queue."""

    status_code = 404


class NotNow(ServiceError):
    """It asks again."""

    status_code = 503


class AgentBuilds:
    def __init__(self, builds: Builds) -> None:
        self._builds = builds
        self._heard: dict[str, float] = {}  # key -> when its command asked last (monotonic)
        self._collect: dict[str, tuple[int, int, BuildState]] = {}  # key -> server, attempt, its end: the command fetches the result files
        self._taken: set[str] = set()  # ... and has them

    def ready(self, project: Project) -> bool:
        return build_service.enabled(project) and self._builds._runs.runners.builds_command(project.id)

    def environment(self, project: Project, agent: Agent, owner: str) -> dict[str, str]:
        """For a turn (``run:<id>``) or a job (``job:<its id on the runner>``). Nothing: there the command only runs what it is given."""
        if not self.ready(project):
            return {}
        return {"PLAINBOARD_BUILDS": sign_builds_token(owner, agent.id), "PLAINBOARD_BUILDS_URL": get_config().internal_url, "PLAINBOARD_WORKSPACE": workspace_path(project, agent)}

    # ------------------------------------------------------------------ what the command asks

    @staticmethod
    async def _lives(s: AsyncSession, owner: str) -> bool | None:
        """Whether the turn or job still goes on. None: a job that only just started is not in the database yet."""
        what, _, name = owner.partition(":")
        if what == "run":
            return await s.scalar(select(Run.status).where(Run.id == int(name))) == RunStatus.RUNNING
        status = await s.scalar(select(Job.status).where(Job.runner_id == name))
        return None if status is None else status == JobStatus.RUNNING

    async def who(self, s: AsyncSession, token: str) -> tuple[str, Agent] | None:
        """The owner and agent a token stands for; None: not valid, or no longer."""
        if (read := read_builds_token(token)) is None:
            return None
        owner, agent_id = read
        lives = await self._lives(s, owner)
        if lives is None:
            raise NotNow("The job is only just starting")
        agent = await s.get(Agent, agent_id) if lives else None
        return (owner, agent) if agent is not None else None

    async def _get(self, s: AsyncSession, owner: str, key: str) -> Build:
        build = await build_service.by_key(s, key)
        if build is None or build.owner != owner:
            raise NotHere("No such build")
        self._heard[key] = time.monotonic()
        return build

    async def submit(self, s: AsyncSession, owner: str, agent: Agent, body: AgentBuildIn) -> AgentBuildOut:
        if await build_service.by_key(s, body.id) is not None:  # asked again after a broken line
            return await self.state(s, owner, body.id)
        project = await s.get(Project, agent.project_id)
        if project is None or not self.ready(project):
            raise NotHere("This project does not build on build servers")
        if not self._builds._runs.runners.ready(project.id):
            raise NotNow("The project's runner is not connected")
        repos = {r.name: r for r in repo_service.accessible(agent, await repo_service.list_for_project(s, project.id))}
        if any(x.folder not in repos for x in body.sources):
            raise NotHere("Not a repository of this agent")
        env, command, why = await self._without_secrets(s, project, body)
        if why and body.no_local:
            return AgentBuildOut(do="done", end="stopped", no_server=True, reason=f"{why[0].upper()}{why[1:]}.")
        why = f"On the project's runner: {why}." if why else ""
        await s.commit()
        run = await s.get(Run, int(owner[4:])) if owner.startswith("run:") else None
        task_id = run.task_id if run else await _task_of_job(s, owner[4:])
        repo = repos[body.sources[0].folder]
        self._heard[body.id] = time.monotonic()
        try:
            state = await self._builds.submit(
                project, repo, key=body.id, kind=build_service.AGENT, slot=f"agent-{agent.id}", commit=body.sources[0].commit, command=command,
                pack={"workspace": workspace_path(project, agent)}, here={"env": env, "why": why, **({"no_local": True} if body.no_local else {})}, agent_id=agent.id, task_id=task_id,
                neighbours=[(repos[x.folder], x.commit) for x in body.sources[1:]], owner=owner, subdir=body.subdir, results=body.results, fails={"here": True} if why else {},
            )  # fmt: skip
        except IntegrityError:  # asked twice at once
            state = True
        if state is None:
            raise NotHere("This project does not build on build servers")
        return await self.state(s, owner, body.id)

    @staticmethod
    async def _without_secrets(s: AsyncSession, project: Project, body: AgentBuildIn) -> tuple[dict[str, str], str, str]:
        """What of it may go to a build server, and why it may not at all: with a secret the project has not released
        it runs on the project's runner, where the agent has all of them. The row then holds no secret either."""
        released = set(build_service.settings_of(project).secrets)
        env = {k: v for k, v in body.env.items() if not k.startswith(("PLAINBOARD_", "TINI_"))}
        credentials = await permissions.credentials(s, project)
        redact = secret_service.redactor({**credentials.secrets, "GH_TOKEN": credentials.github_token or "", "GIT_SSH_KEY": credentials.git_ssh_key or ""})
        env = {k: v for k, v in env.items() if k not in released}  # it gets these anyway
        hidden = [k for k, v in env.items() if k.startswith(PRIVATE) or k in credentials.secrets or redact(v) != v]
        command = redact(body.command)
        if hidden or command != body.command:
            return {}, command, f"it uses {', '.join(hidden[:3]) or 'a secret'}, which is not released for builds"
        return env, command, body.here

    async def state(self, s: AsyncSession, owner: str, key: str) -> AgentBuildOut:
        b = await self._get(s, owner, key)
        out = AgentBuildOut(do="wait", running=b.status == BuildStatus.RUNNING, log_path=b.here.get("log", ""), log=b.log_no, reason=b.reason)
        if b.status == BuildStatus.QUEUED:
            out.detail = self._builds._details.get(b.id, "")
        if b.status == BuildStatus.DONE:
            self._heard.pop(key, None)
            return out.model_copy(update={"do": "done", "end": b.end, "exit_code": b.exit_code, "no_server": b.stop == build_service.NOWHERE})
        if b.on_runner and b.status == BuildStatus.RUNNING:
            return out.model_copy(update={"do": "local"})
        if key in self._collect and key not in self._taken and self._collect[key][1] == b.log_no:
            state = self._collect[key][2]
            return out.model_copy(update={"do": "results", "results_missing": state.results_missing, "results_error": state.results_error})
        return out

    async def results(self, s: AsyncSession, owner: str, key: str, log_no: int, offset: int) -> tuple[int, AsyncIterator[bytes]]:
        """The archive's size, and what of it follows ``offset``, a piece at a time."""
        await self._get(s, owner, key)
        found = self._collect.get(key)
        if found is None or found[1] != log_no:
            raise ServiceError("Its result files are gone", 409)
        await s.commit()
        client, size = self._builds.servers.client(found[0]), found[2].results_bytes
        first = await client.results(key, offset, min(CHUNK, size - offset)) if offset < size else b""

        async def pieces() -> AsyncIterator[bytes]:
            at, piece = offset, first
            while piece:
                yield piece
                at += len(piece)
                self._heard[key] = time.monotonic()
                piece = await client.results(key, at, min(CHUNK, size - at)) if at < size else b""

        return size, pieces()

    async def end(self, s: AsyncSession, owner: str, key: str, body: AgentBuildEnd) -> None:
        b = await self._get(s, owner, key)
        if body.exit_code is not None:
            if b.on_runner and b.status == BuildStatus.RUNNING:
                await self._builds._finish(s, b, "exited", body.exit_code)
        elif b.status != BuildStatus.DONE and b.log_no == body.log and key in self._collect:
            self._taken.add(key)
            self._builds.wake()

    async def cancel(self, s: AsyncSession, owner: str, key: str) -> None:
        await self._builds.cancel(s, await self._get(s, owner, key), why="The command was interrupted.")

    # ------------------------------------------------------------------ for the queue

    def collected(self, b: Build, server_id: int, state: BuildState) -> bool:
        """The command ended on the server. False: its result files are still to be fetched; until then it is not over,
        for should the server go away now, it has to run again."""
        if not b.results or b.key in self._taken:
            return True
        self._collect[b.key] = (server_id, b.log_no, state)
        return False

    def anew(self, key: str) -> None:
        """This attempt is over, or no longer counts."""
        self._collect.pop(key, None)
        self._taken.discard(key)

    async def sweep(self, s: AsyncSession) -> None:
        """Cancel what nobody waits for any more."""
        now = time.monotonic()
        for b in list(await s.scalars(select(Build).where(Build.kind == build_service.AGENT, Build.status.in_(ACTIVE_BUILDS)))):
            silent = now - self._heard.setdefault(b.key, now) > SILENT_SECONDS  # after a restart of the app it counts from now
            if silent or await self._lives(s, b.owner) is False:
                log.info("Build %s: nobody waits for it any more", b.id)
                try:
                    await self._builds.cancel(s, b, why="Its command is gone." if silent else "The turn or job it belongs to is over.")
                except ServiceError as exc:
                    log.info("Build %s not stopped: %s", b.id, exc)
                self._heard.pop(b.key, None)


async def _task_of_job(s: AsyncSession, runner_id: str) -> int | None:
    from ..models import Assignment

    return await s.scalar(select(Assignment.task_id).join(Job, Job.assignment_id == Assignment.id).where(Job.runner_id == runner_id))


def sources(repo: Any, neighbours: list[tuple[Any, str]], commit: str, pack: dict[str, str]) -> list[dict[str, Any]]:
    return [{"repository": r.id, "folder": r.name, "commit": c, **pack} for r, c in [(repo, commit), *neighbours]]
