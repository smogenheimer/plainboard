"""The builds of projects that use build servers (#299): handed out, followed, and brought to one result.

A check run of such a project becomes a row in ``builds`` (``submit``) instead of a job on the project's runner.
On that runner a job without a process shows it (the mirror job), so everything that reads a job's log works as
before. ``services/builds.choose`` picks what runs next and where; the code goes from the runner to the server
as a git pack through the app, which never holds it whole.

What a build says and what a machine did are kept apart (``BuildEnd``). Only ``exited`` is a result of the code.
Everything else is the machine's: the build goes back to the queue, to another server or at last to the
project's runner, and nobody hears of a failure. A result counts once (``_finish``), also when a server that was
taken for lost comes back with one.

The rows are the truth. A restart of the app loses nothing: the builder keeps a build and its output until it is
told to forget it, and its key is the same everywhere. ``look`` is how others read the state of a job that may
be a build: jobs that are none cost no query (``keys``)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from plainboard_protocol import JobState, TrainCheckSpec
from plainboard_protocol.builds import MAX_OBJECTS, NAME, SHA, BuildCode, BuildEnvironment, BuilderLimits, BuildHeadsSpec, BuildPackSpec, BuildPlace, BuildSource, BuildSpec, BuildState
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import INSTALLATION, bus, personal
from ..models import ACTIVE_BUILDS, Agent, Build, BuildServer, BuildStatus, Job, JobStatus, Project, Promotion, PromotionStatus, Repository, Train, TrainStatus, utcnow
from ..services import agents as agent_service
from ..services import builds as build_service
from ..services import permissions, runner_update
from ..services import secrets as secret_service
from ..services import settings as settings_service
from ..services import version as version_service
from ..services.errors import ServiceError
from ..services.runners import short
from ..services.util import truncate
from . import build_answers as answers
from . import inbox, prompts
from .agent_builds import AgentBuilds, sources
from .build_servers import BuilderRefused, BuildServers
from .build_watch import BuildWatch
from .runner_client import RunnerError, RunnerRefused, RunnerUnavailable, UpdateRefused
from .tunnel import Tunnel

if TYPE_CHECKING:
    from .run_manager import RunManager

log = logging.getLogger(__name__)

BUSY_SECONDS, IDLE_SECONDS = 3.0, 30.0  # between looks: while there are builds, and otherwise
AGENT_SECONDS = 1.0  # ... while an agent waits for one of its own: some take only seconds
AWAY_SECONDS = 120.0  # a line broken for less: its builds go on there and the output is caught up
GRACE_SECONDS = 30.0  # a server away this short (also just after the app started) is waited for before the runner takes over
TESTING_SECONDS = 120.0  # ... and one that connected this short ago and still tests itself
STATUS_SECONDS, TESTING_LOOK_SECONDS = 30.0, 5.0
AVOID_SECONDS = 600.0  # a server without room for a build, or that refused it, is not asked again before
RETRY_SECONDS = 15.0  # the line broke while a build was handed over
MUTE_SECONDS = 180.0  # connected, but it does not say how it is: it gets nothing new
SILENT_SECONDS = 600.0  # ... or says nothing about its builds: they are lost
PREPARING_SECONDS = 3 * 3600.0  # longer than fetching an image, the checkout and a setup script may take together
OVERDUE_SECONDS = 300.0  # after a build's time limit its server should have stopped it
LONGEST_SECONDS = 7 * 86400.0  # a build took at most, whatever its server says
GOODBYE_SECONDS = 10.0  # for a server that is removed to stop its builds
MACHINE_SECONDS = 300.0  # how often a server's numbers are written down, for when it is away
KEEP = timedelta(days=30)  # builds that ended
COPY_ROUNDS = 8  # chunks of output copied per look and build
CARRY_BYTES = 64 * 1024
MAX_LOST = 2  # lost so often: then the project's runner
TAIL_BYTES = 4000
SIGN_BYTES = 128 * 1024  # of the output's end, looked through for a want of memory
EXIT_CODES = {build_service.LIMIT: 124, build_service.CANCELLED: 130, build_service.NOWHERE: 69}  # 69: as pb-build itself then ends (runner build_command.py)

AGAIN = {
    "lost": "Runs again: the build server was gone.",
    "disk": "Runs again: the build server had no room left on its disk.",
    "memory": "Runs again with more memory: it was not enough.",
    "environment": "Runs again elsewhere: the project's image or setup script failed on the build server.",
    "access": "Runs again on the project's runner: git asked for a sign-in, which a build server does not have.",
}
NO_MEMORY = "It needs more memory than any build server has."


def _builds(n: int) -> str:
    return "1 build is running" if n == 1 else f"{n} builds are running"


class Builds:
    def __init__(self, runs: RunManager) -> None:
        self._runs = runs
        self.servers = BuildServers(runs.runners)
        self.keys: set[str] = set()  # jobs that are builds
        self.agents = AgentBuilds(self)  # those agents start themselves
        self.watch = BuildWatch(self)
        self._details: dict[int, str] = {}  # build that waits -> more about why (AgentBuildOut.detail)
        self._agent_waits = False
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._tasks: dict[tuple[str, int], asyncio.Task[None]] = {}  # (what, server or project) -> being looked at (_begin)
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()  # build -> two servers may have it
        self._giving: dict[int, asyncio.Task[None]] = {}  # build -> being handed over
        self._ending: set[int] = set()  # builds being cancelled on the runner
        self._given: dict[int, float] = {}  # build -> when that ended (monotonic)
        self._copied: dict[str, tuple[int, int, bytes]] = {}  # key -> bytes read at the server, length of the log, an unfinished line
        self._new: set[int] = set()  # servers that connected and were not compared with the rows yet
        self._fresh: set[int] = set()  # ... and did not get their limits yet (not in ``connected``: nothing is read from the socket before that returns)
        self._asked: dict[int, float] = {}  # server -> when its status was read (monotonic)
        self._written: dict[int, tuple[float, bool]] = {}  # server -> when its numbers were written down, and whether it was ready
        self._avoid: dict[tuple[int, int], float] = {}  # (build, server) -> not before (monotonic)
        self._later: dict[int, float] = {}  # build -> not handed out before (monotonic)
        self._no_update: dict[int, tuple[str, float]] = {}  # server -> the version it did not take, not before (monotonic)
        self._restarted: dict[int, float] = {}  # server -> when it was told to restart for its update (monotonic)
        self._mute: dict[int, float] = {}  # server -> since when it does not answer how it is (monotonic)
        self._silent: dict[int, float] = {}  # server -> since when it is asked about its builds without an answer (monotonic)
        self._cleaned = time.monotonic()

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """What ran when the app stopped is picked up. A build whose check nobody waits for any more (the app went
        down before the train was stored) is dropped."""
        async with self._runs._sm() as s:
            builds = list(await s.scalars(select(Build).where(Build.status.in_(ACTIVE_BUILDS))))
            waited: set[str] = set()
            for column, open_ in ((Job.runner_id, Job.status == JobStatus.RUNNING), (Train.job_id, Train.status == TrainStatus.CHECKING), (Promotion.job_id, Promotion.status == PromotionStatus.CHECKING)):
                waited |= set(await s.scalars(select(column).where(open_, column.is_not(None))))
            if waited:
                self.keys |= set(await s.scalars(select(Build.key).where(Build.key.in_(waited))))
            for build in builds:
                if build.key not in waited and build.kind != build_service.AGENT:  # whether an agent still waits is seen soon (AgentBuilds.sweep)
                    build.status, build.end, build.stop, build.finished_at = BuildStatus.DONE, "stopped", build_service.CANCELLED, utcnow()
                    build.reason = "Nothing waited for its result any more."
                elif build.on_runner and build.status == BuildStatus.PREPARING:
                    for field, value in self._queued("").items():
                        setattr(build, field, value)
            for server_id in await s.scalars(select(BuildServer.id)):
                self.servers.away_for(server_id)  # counts from now
            await s.commit()
        self._task = asyncio.create_task(self._loop(), name="builds")

    async def stop(self) -> None:
        tasks = [t for t in (self._task, *self._tasks.values(), *self._giving.values()) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.servers.aclose()

    def _lock(self, build_id: int) -> asyncio.Lock:
        return self._locks.setdefault(build_id, asyncio.Lock())

    def wake(self) -> None:
        self._wake.set()

    def changed(self, owner_id: int | None = None) -> None:
        """Something about the servers or who may use them changed. ``owner_id``: whose server it is."""
        bus.publish(INSTALLATION, "build_servers.updated")
        if owner_id is not None:
            bus.publish(personal(owner_id), "build_servers.updated")
        self.wake()

    async def _loop(self) -> None:
        while True:
            self._wake.clear()
            busy = True
            try:
                busy = await self.tick()
            except Exception:
                log.exception("Looking at the builds failed")
            try:
                await asyncio.wait_for(self._wake.wait(), (AGENT_SECONDS if self._agent_waits else BUSY_SECONDS) if busy or self._new or self._testing() else IDLE_SECONDS)
            except TimeoutError:
                pass

    def _testing(self) -> bool:
        return any(self.servers.connected(i) and not ((status := self.servers.status.get(i)) and status.ready) for i in self.servers.tunnels)

    async def tick(self, wait: bool = False) -> bool:
        """One look at servers and builds. Whatever asks another machine is a task of its own, one at a time each, so
        a server or runner that hangs holds up no other. ``wait``: for these too (tests). False: nothing to follow."""
        for server_id in [i for i in self.servers.tunnels if self.servers.connected(i)]:
            self._begin(("look", server_id), lambda i=server_id: self._look_at(i))
        if wait:
            await asyncio.gather(*self._tasks.values())
        self._begin(("watch", 0), self.watch.look)
        async with self._runs._sm() as s:
            if time.monotonic() - self._cleaned > 3600:
                self._cleaned = time.monotonic()
                await s.execute(delete(Build).where(Build.status == BuildStatus.DONE, Build.finished_at < utcnow() - KEEP))
                await s.commit()
            rows = (await s.execute(select(Build.id, Build.status, Build.server_id, Build.on_runner, Build.project_id, Build.kind).where(Build.status.in_(ACTIVE_BUILDS)))).all()
            self._agent_waits = any(r.kind == build_service.AGENT for r in rows)
            if self._agent_waits:
                await self.agents.sweep(s)
        given = [r for r in rows if r.status != BuildStatus.QUEUED]
        used = {r.server_id for r in given if r.server_id is not None}
        for server_id in used | self._new:
            if self.servers.connected(server_id):
                self._begin(("builds", server_id), lambda i=server_id: self._compare(i))
            if server_id in used and (self.servers.away_for(server_id) >= AWAY_SECONDS or self._is_silent(server_id)):
                self._begin(("lost", server_id), lambda i=server_id: self._all_lost(i))
        for build_id in [r.id for r in given if r.server_id is None and not r.on_runner and r.id not in self._giving]:
            self._begin(("orphan", build_id), lambda i=build_id: self._orphan(i))  # its server was removed just as it went there
        for project_id in {r.project_id for r in given if r.on_runner}:
            self._begin(("runner", project_id), lambda i=project_id: self._follow_here(i))
        if wait:
            await asyncio.gather(*self._tasks.values())
        if rows:
            await self._hand_out()
        return bool(rows)

    def _begin(self, what: tuple[str, int], work: Callable[[], Awaitable[None]]) -> None:
        if what in self._tasks:
            return

        async def run() -> None:
            try:
                await work()
            except RunnerError as exc:  # it is away: with the next look
                log.info("Builds: %s %s not looked at: %s", *what, exc)
            except Exception:
                log.exception("Builds: looking at %s %s failed", *what)

        task = self._tasks[what] = asyncio.create_task(run(), name=f"builds-{what[0]}-{what[1]}")
        task.add_done_callback(lambda _: self._tasks.pop(what, None))

    # ------------------------------------------------------------------ servers

    async def connected(self, server_id: int, tunnel: Tunnel, hello: dict) -> None:
        hello = answers.hello(hello)
        tunnel.unread_most = answers.UNREAD
        self.servers.attach(server_id, tunnel, hello)
        self._mute.pop(server_id, None)
        self._silent.pop(server_id, None)
        self._new.add(server_id)
        self._fresh.add(server_id)
        self._asked.pop(server_id, None)
        self._written.pop(server_id, None)
        version, owner_id = hello["version"], None
        async with self._runs._sm() as s:
            if (server := await s.get(BuildServer, server_id)) is not None:
                server.version, server.last_seen_at, owner_id = version, utcnow(), server.owner_id
                await s.commit()
        failed = (hello.get("update") or {}).get("failed") or {}
        own = version_service.running_commit()
        if failed and short(str(failed.get("commit") or "")) == short(own) and time.time() - float(failed.get("at") or 0) < runner_update.RETRY_SECONDS:
            self._not_updated(server_id, own, str(failed.get("reason") or "it did not come back"))
        elif short(version) == short(own):
            self.servers.update_problem.pop(server_id, None)
        log.info("Build server %s connected (version %s)", server_id, version or "?")
        self.changed(owner_id)

    async def gone(self, server_id: int, tunnel: Tunnel) -> None:
        if not self.servers.detach(server_id, tunnel):
            return
        owner_id = None
        async with self._runs._sm() as s:
            if (server := await s.get(BuildServer, server_id)) is not None:
                server.last_seen_at, owner_id = utcnow(), server.owner_id
                if self.servers.dropped(server):
                    log.warning("Build server %s is paused: %s", server_id, server.paused_reason)
                await s.commit()
        self.changed(owner_id)

    async def send_limits(self, server: BuildServer) -> None:
        if self.servers.connected(server.id):
            try:
                await self.servers.client(server.id).set_limits(BuilderLimits.model_validate(server.limits or {}))
            except RunnerError as exc:
                log.info("Limits not sent to build server %s: %s", server.id, exc)

    async def server_goes(self, server_id: int) -> None:
        """It is removed: what it had goes back to the queue, and nothing is counted as lost."""
        async with self._runs._sm() as s:
            builds = list(await s.scalars(select(Build).where(Build.server_id == server_id, Build.status.in_(ACTIVE_BUILDS))))
            await s.commit()
            for build in builds:
                await self._end_giving(build.id)
            try:
                await asyncio.wait_for(asyncio.gather(*(self._forget_there(server_id, b.key) for b in builds)), GOODBYE_SECONDS)
            except TimeoutError:
                log.info("Build server %s was removed and did not say that it stopped its builds", server_id)
            for build in builds:
                await self._again(s, build, "Runs again: its build server was removed.")

    async def _orphan(self, build_id: int) -> None:
        async with self._runs._sm() as s:
            b = await s.get(Build, build_id)
            if b is not None and b.status in (BuildStatus.PREPARING, BuildStatus.RUNNING) and b.server_id is None and not b.on_runner and build_id not in self._giving:
                await self._again(s, b, "Runs again: its build server was removed.")

    def _is_silent(self, server_id: int) -> bool:
        return time.monotonic() - self._silent.get(server_id, time.monotonic()) >= SILENT_SECONDS

    async def _look_at(self, server_id: int) -> None:
        """Its state and numbers now and then, folders of deleted projects, and its self-update."""
        known = self.servers.status.get(server_id)
        if time.monotonic() - self._asked.get(server_id, -1e9) < (STATUS_SECONDS if known and known.ready else TESTING_LOOK_SECONDS):
            return
        self._asked[server_id] = time.monotonic()
        client = self.servers.client(server_id)
        try:
            try:
                status = await client.status()
            except RunnerError:
                if time.monotonic() - self._mute.setdefault(server_id, time.monotonic()) >= MUTE_SECONDS:
                    self.servers.status.pop(server_id, None)
                raise
            self._mute.pop(server_id, None)
            if server_id in self.servers.updating and time.monotonic() - self._restarted.get(server_id, 0) > TESTING_SECONDS:
                self.servers.updating.discard(server_id)  # it never went away
            at, ready = self._written.get(server_id, (-1e9, not status.ready))
            async with self._runs._sm() as s:  # no database connection waits for the server's answers
                server = await s.get(BuildServer, server_id)
                if server is None:
                    return
                limits, goes, owner_id = BuilderLimits.model_validate(server.limits or {}), list(server.forget or []), server.owner_id
            if server_id in self._fresh:
                await client.set_limits(limits)
                self._fresh.discard(server_id)
            self.servers.status[server_id] = status
            if ready != status.ready or time.monotonic() - at > MACHINE_SECONDS:
                self._written[server_id] = (time.monotonic(), status.ready)
                machine = status.model_dump(mode="json", exclude={"warm", "ready", "problem"})
                async with self._runs._sm() as s:
                    await s.execute(update(BuildServer).where(BuildServer.id == server_id).values(machine=machine, last_seen_at=utcnow()))
                    await s.commit()
                self.changed(owner_id)
            for project_id in goes:
                await client.forget_project(project_id)
                async with self._runs._sm() as s:
                    if (server := await s.get(BuildServer, server_id)) is None:
                        return
                    server.forget = [i for i in server.forget or [] if i != project_id]
                    await s.commit()
            self._new.add(server_id)  # what it runs for a repository or project that is gone since
            await self._update(server_id)
        except RunnerError as exc:
            log.info("Build server %s not looked at: %s", server_id, exc)
        except Exception:
            log.exception("Looking at build server %s failed", server_id)

    # --- its self-update, like an external runner's (runner_updates.py): containers survive it, so nothing is
    # drained; only no build may be on its way there.

    def _not_updated(self, server_id: int, own: str, why: str) -> None:
        self._no_update[server_id] = (own, time.monotonic() + runner_update.RETRY_SECONDS)
        self.servers.update_problem[server_id] = f"It could not update itself to PlainBoard's version ({truncate(why, 200)}). On its machine: docker compose pull && docker compose up -d"

    async def _update(self, server_id: int) -> None:
        own, version = version_service.running_commit(), str((self.servers.hello.get(server_id) or {}).get("version") or "")
        if not own or not version or short(own) == short(version) or server_id in self.servers.updating:
            return
        blocked, until = self._no_update.get(server_id, ("", 0.0))
        if blocked == own and time.monotonic() < until:
            return
        bundle = await asyncio.to_thread(runner_update.bundle, own)
        if bundle is None:
            return
        client = self.servers.client(server_id)
        try:
            await client.stage_update(bundle.data, bundle.sha256, bundle.commit)
        except RunnerError as exc:
            if isinstance(exc, UpdateRefused):
                self._not_updated(server_id, own, str(exc))
                async with self._runs._sm() as s:
                    self.changed(await s.scalar(select(BuildServer.owner_id).where(BuildServer.id == server_id)))
            else:
                self._no_update[server_id] = (own, time.monotonic() + AVOID_SECONDS)
            return
        async with self._runs._sm() as s:
            giving = set(await s.scalars(select(Build.server_id).where(Build.id.in_(list(self._giving))))) if self._giving else set()
        if server_id in giving:
            return  # with the next look
        self.servers.updating.add(server_id)
        self._restarted[server_id] = time.monotonic()
        try:
            await client.restart_update(own)
            self._no_update[server_id] = (own, time.monotonic() + AVOID_SECONDS)  # should it come back as it was without a word why
        except RunnerError as exc:
            self.servers.updating.discard(server_id)
            log.info("Build server %s did not restart for its update: %s", server_id, exc)

    # ------------------------------------------------------------------ a check run becomes a build

    async def submit(
        self, project: Project, repo: Repository, *, key: str, kind: str, slot: str, commit: str, command: str, pack: dict[str, str], here: dict[str, Any],
        seconds: int | None = None, agent_id: int | None = None, task_id: int | None = None, neighbours: list[tuple[Repository, str]] | None = None, **more: Any,
    ) -> JobState | None:  # fmt: skip
        """Queue a command on ``commit``. None: this project does not build on servers (its switch is off, or its
        runner is too old), so the caller runs it as ever. ``pack``: where the project's runner has the commit
        ({train} or {workspace, folder}); ``here``: how it runs on that runner as the last resort; ``neighbours``: other
        repositories it needs next to its own, with their commits; ``more``: further columns of an agent's own build."""
        if not build_service.enabled(project) or not self.servers.runner_ready(project.id) or not re.match(NAME, repo.name) or not re.match(SHA, commit):
            return None
        try:
            state = await self._runs.runners.of(project.id).mirror_job(key)
        except RunnerRefused as exc:
            if exc.status in (404, 405):
                return None
            raise
        async with self._runs._sm() as s:
            servers = [x for x in await s.scalars(select(BuildServer)) if self._takes(project, x, kind)]
            ready = [x for x in servers if self.servers.state(x)[0] == "connected"]
            memory, cpus, disk = await build_service.needs(s, repo.id, command, max(map(build_service.memory_of, ready or servers), default=0))
            if kind == build_service.AGENT:
                here = {**here, "log": state.log_path}
            build = Build(
                key=key, project_id=project.id, repository_id=repo.id, agent_id=agent_id, task_id=task_id, kind=kind, slot=slot, command=command,
                sources=sources(repo, neighbours or [], commit, pack), here=here, seconds=seconds, memory_mb=memory, cpus=cpus, disk_mb=disk,
                family=build_service.family(command), **{"fails": {}, **more},
            )  # fmt: skip
            s.add(build)
            await s.commit()
            if kind != build_service.AGENT:  # no job is one
                self.keys.add(key)
            await self._tell(s, build)
        self.wake()
        return state

    async def look(self, s: AsyncSession, project_id: int, key: str) -> tuple[JobState | None, Build | None]:
        """The state of a job, and its build if it is one. Then the row says whether it is over: the runner may have
        restarted and lost the job that shows it. ``no_result`` tells a build that ended without one."""
        state = (await self._runs.runners.of(project_id).job_status([key])).get(key)
        return await self.seen(s, key, state)

    async def seen(self, s: AsyncSession, key: str, state: JobState | None) -> tuple[JobState | None, Build | None]:
        if key not in self.keys:
            return state, None
        build = await s.scalar(select(Build).where(Build.key == key).execution_options(populate_existing=True))
        if build is None:
            return state, None
        shown = state or JobState(running=True)
        if build.status != BuildStatus.DONE:
            return shown.model_copy(update={"running": True, "exit_code": None}), build
        if build.on_runner and build.end == "lost":
            return None, build
        return shown.model_copy(update={"running": False, "exit_code": build.exit_code if build.end == "exited" else EXIT_CODES.get(build.stop, 1)}), build

    def said(self, b: Build) -> str:
        """Why a build in the queue waits, with what is known of the queue right now."""
        return " ".join(x for x in (b.reason or "Waits for its turn.", self._details.get(b.id, "")) if x)

    async def waits(self, s: AsyncSession, jobs: list[str]) -> dict[str, str]:
        """``services/builds.waits``, with that."""
        return {key: self.said(b) for key, b in (await build_service.queued_of(s, jobs)).items()}

    # ------------------------------------------------------------------ handing out

    async def _hand_out(self) -> None:
        async with self._runs._sm() as s:
            builds = list(await s.scalars(select(Build).where(Build.status.in_(ACTIVE_BUILDS)).order_by(Build.id)))
            queued = [b for b in builds if b.status == BuildStatus.QUEUED and self._later.get(b.id, 0) <= time.monotonic()]
            if not queued:
                return
            now = utcnow()
            projects = {p.id: p for p in await s.scalars(select(Project).where(Project.id.in_({b.project_id for b in builds})))}
            servers = {x.id: x for x in await s.scalars(select(BuildServer))}
            slots = int(await settings_service.get(s, "builds_on_runner") or 0)
            free: dict[str, int] = {}
            for b in builds:
                free.setdefault(self._runner_name(b.project_id), slots)
                if b.on_runner and b.status != BuildStatus.QUEUED:
                    free[self._runner_name(b.project_id)] -= 1
            waiting, nowhere = [], []
            for b in queued:
                if not self._runs.runners.accepts(b.project_id) or not self.servers.runner_ready(b.project_id):
                    await self._waits(s, b, "Waits until the project's runner is ready.")  # its code comes from there
                    continue
                w = self._waiting(b, projects[b.project_id], servers, now)
                if build_service.no_local(b) and (w.must or not w.servers and not w.soon):
                    nowhere.append((b, w))
                else:
                    waiting.append(w)
            running = [
                build_service.Running(b.project_id, b.server_id, b.memory_mb, b.cpus, (b.repository_id, b.slot))
                for b in builds if b.server_id is not None and b.status != BuildStatus.QUEUED
            ]  # fmt: skip
            machines = [
                build_service.Server(x.id, build_service.memory_of(x), build_service.cpus_of(x), {p: frozenset(slots_) for p, slots_ in self.servers.status[x.id].warm.items()})
                for x in servers.values() if self.servers.state(x)[0] == "connected"
            ]  # fmt: skip
            choice = build_service.choose(waiting, machines, running, await build_service.usage(s, now), free)
            by_id = {b.id: b for b in queued}
            self._details = self._more(waiting, choice, running, {name: slots - n for name, n in free.items()}, slots)
            for build_id, why in choice.reasons.items():
                await self._waits(s, by_id[build_id], why)
            for build_id, server_id in choice.start.items():
                b, lock = by_id[build_id], self._lock(build_id)
                if lock.locked():
                    continue  # a server that is back has it (_take_back)
                async with lock:
                    given = await self._set(
                        s, b, Build.status == BuildStatus.QUEUED, status=BuildStatus.PREPARING, attempts=b.attempts + 1, server_id=server_id, on_runner=server_id is None,
                        given=b.given if server_id is None else list(dict.fromkeys([*(b.given or []), server_id])),
                        server_name=servers[server_id].name if server_id is not None else "", reason=self._kept(b),
                    )  # fmt: skip
                    if given:
                        self._giving[build_id] = asyncio.create_task(self._give(build_id, server_id), name=f"build-{build_id}")
                        await self._tell(s, b)
            for b, w in nowhere:
                async with self._lock(b.id):
                    await s.refresh(b)
                    if b.status == BuildStatus.QUEUED:
                        await self._finish(s, b, "stopped", stop=build_service.NOWHERE, reason=self._nowhere(b, w))
        for server_id in {x for x in choice.start.values() if x is not None}:
            log.info("Builds given to build server %s", server_id)

    @staticmethod
    def _more(waiting: list[build_service.Waiting], choice: build_service.Choice, running: list[build_service.Running], here: dict[str, int], slots: int) -> dict[int, str]:
        """How many builds are running where these want to, and their place. ``here``: builds each runner has."""
        there = [r.server for r in running] + [x for x in choice.start.values() if x is not None]
        out = {}
        for w in waiting:
            if (place := choice.places.get(w.id)) is not None:
                on = here.get(w.runner or "", 0) + sum(1 for x in waiting if x.runner == w.runner and choice.start.get(x.id, 0) is None)
                out[w.id] = (
                    f"{_builds(on)} there, at most {slots} at once. It is about number {place[0]} of {place[1]} in the queue; that can change, as projects take turns."
                    if slots
                    else "The runner takes no builds (its limit is 0)."
                )
            elif choice.reasons.get(w.id) in (build_service.FULL, build_service.BUSY):
                out[w.id] = f"{_builds(sum(1 for x in there if x in w.servers))} on the build servers it may use."
        return out

    @staticmethod
    def _nowhere(b: Build, w: build_service.Waiting) -> str:
        """Why no build server can take a build that must not run on the runner."""
        if code := b.fails.get("code"):
            return f"A build server can't have its code: {code}."
        if w.must:
            return NO_MEMORY if b.fails.get("memory") and not int(b.fails.get("lost") or 0) >= MAX_LOST else "The build servers it ran on were gone before it ended."
        return build_service.ENDS.get(w.why, build_service.NOT_READY)

    def _runner_name(self, project_id: int) -> str:
        return str(self._runs.runners.runner_id(project_id) or "built-in")

    @staticmethod
    def _kept(b: Build) -> str:
        """What is said about it for good: that it ran again, or why only the runner can run it."""
        return b.reason if b.reason in AGAIN.values() else b.here.get("why", "")

    def _usable(self, project: Project, server: BuildServer, b: Build) -> bool:
        """May the project build there, and can the server take something now? Asked again when a build goes there."""
        return (
            build_service.enabled(project)
            and build_service.may_use(server, project)
            and build_service.arch_ok(project, server)
            and not build_service.broken(project, server)
            and project.id not in (server.forget or [])  # what is there is a deleted project's with the same id
            and self.servers.state(server)[0] == "connected"
            and server.id not in self.servers.updating
            and self._avoid.get((b.id, server.id), 0) <= time.monotonic()
            and (b.kind != build_service.AGENT or self.servers.takes_agents(server.id))
        )

    def _takes(self, project: Project, server: BuildServer, kind: str) -> bool:
        """Would it take the project's builds once it is there? Then its memory is some they can have."""
        return (
            server.enabled
            and bool(server.machine)
            and build_service.may_use(server, project)
            and build_service.arch_ok(project, server)
            and not build_service.broken(project, server)
            and (kind != build_service.AGENT or not self.servers.connected(server.id) or self.servers.takes_agents(server.id))
        )

    async def _memory(self, s: AsyncSession, project: Project, b: Build) -> tuple[int, int]:
        """What it had on its server, and the most any server can give it."""
        servers = list(await s.scalars(select(BuildServer)))
        had = min([b.memory_mb, *(build_service.memory_of(x) for x in servers if x.id == b.server_id)])
        return had, max((build_service.memory_of(x) for x in servers if self._takes(project, x, b.kind)), default=0)

    def _soon(self, server: BuildServer) -> bool:
        """About to be there: it only just left (or the app only just started), or it tests itself after connecting."""
        state, problem = self.servers.state(server)
        if not server.enabled:
            return False
        if state == "away":
            return self.servers.away_for(server.id) < GRACE_SECONDS
        return state == "testing" and not problem and time.monotonic() - self.servers.connected_at.get(server.id, 0) < TESTING_SECONDS

    def _updates(self, server: BuildServer) -> bool:
        return server.enabled and server.id in self.servers.updating

    def _waiting(self, b: Build, project: Project, servers: dict[int, BuildServer], now: datetime) -> build_service.Waiting:
        settings = build_service.settings_of(project)
        shared = [x for x in servers.values() if settings.enabled and build_service.may_use(x, project) and build_service.arch_ok(project, x)]
        fit = [x for x in shared if not build_service.broken(project, x)]
        why = build_service.NO_SERVER
        if not shared:
            why = build_service.NOT_SHARED
        elif not fit:
            why = build_service.BROKEN
        if had := b.fails.get("had"):  # only where it gets what it is to have now, or all there is
            larger = [x for x in fit if self._takes(project, x, b.kind) and build_service.memory_of(x) > had]
            enough = min(b.memory_mb, max(map(build_service.memory_of, larger), default=0))
            if fit:
                why = build_service.LARGER
            fit = [x for x in larger if build_service.memory_of(x) >= enough]
        only_here = bool(b.fails.get("code") or b.fails.get("here"))
        falls_back = settings.fallback == "runner" or not settings.enabled or only_here
        never = build_service.no_local(b)  # then ``must`` is where it ends (_hand_out)
        return build_service.Waiting(
            id=b.id, project=b.project_id, kind=b.kind, waited=(now - b.created_at).total_seconds(), memory_mb=b.memory_mb, cpus=b.cpus, place=(b.repository_id, b.slot),
            servers=frozenset(x.id for x in fit if self._usable(project, x, b)), soon=any(self._soon(x) or never and self._updates(x) for x in fit),
            runner=self._runner_name(b.project_id) if falls_back and not never else None, must=(falls_back or never) and bool(b.fails.get("runner") or only_here), why=why,
        )  # fmt: skip

    async def _waits(self, s: AsyncSession, b: Build, why: str) -> None:
        if b.reason != why:
            b.reason = why
            await s.commit()
            await self._tell(s, b)

    async def _give(self, build_id: int, server_id: int | None) -> None:
        try:
            await (self._run_here(build_id) if server_id is None else self._send(build_id, server_id))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Build %s was not handed over", build_id)
            await self._not_given(build_id, None)
        finally:
            self._giving.pop(build_id, None)
            self._given[build_id] = time.monotonic()
            self.wake()

    async def _not_given(self, build_id: int, server_id: int | None, why: str = "", **fails: Any) -> None:
        """Nothing of it runs yet: back to the queue, to be tried again in a moment, or not on that server for a while."""
        async with self._runs._sm() as s:
            b = await s.get(Build, build_id)
            if b is None or b.status != BuildStatus.PREPARING:
                return
            if server_id is not None:
                self._avoid[build_id, server_id] = time.monotonic() + AVOID_SECONDS
            else:
                self._later[build_id] = time.monotonic() + RETRY_SECONDS
            b.fails = {**b.fails, **fails}
            await self._again(s, b, why)

    async def _send(self, build_id: int, server_id: int) -> None:
        """The code, then the start. The right is looked at once more: it may have been withdrawn since."""
        async with self._runs._sm() as s:
            b, server = await s.get(Build, build_id), await s.get(BuildServer, server_id)
            project = await s.get(Project, b.project_id) if b else None
            if b is None or project is None or b.status != BuildStatus.PREPARING:
                return
            if server is None or not self._usable(project, server, b):
                await self._again(s, b, "")
                return
            settings = build_service.settings_of(project)
            released = secret_service.env([x for x in await permissions.secrets(s, project) if x.name in settings.secrets]) if settings.secrets else {}
            spec = BuildSpec(
                id=b.key, project=project.id, slot=b.slot, sources=[BuildSource(repository=x["repository"], folder=x["folder"], commit=x["commit"]) for x in b.sources],
                cwd=b.sources[0]["folder"], command=b.command, environment=BuildEnvironment(image=settings.image, setup_script=project.setup_script or ""), env={**b.here.get("env", {}), **released},
                subdir=b.subdir, results=b.results or [],
                memory_mb=max(min(b.memory_mb, build_service.memory_of(server)), 256), disk_mb=b.disk_mb, seconds=b.seconds,
                cpus=(server.limits or {}).get("cpus"),
            )  # fmt: skip
            places, failed, detached = list(b.sources), bool(b.fails.get("pack")), bool(b.here.get("clean_head"))
        client = self.servers.client(server_id)
        started = False
        try:
            for n, place in enumerate(places):
                spec.sources[n], problem = await self._describe(spec.project, place, detached)
                if problem:
                    await self._not_given(build_id, server_id, f"Runs on the project's runner. A build server can't have its code: {problem}."[:500], code=problem[:400])
                    return
            for source, place in zip(spec.sources, places, strict=True):
                await self._send_code(client, spec, source, place)
            if not await self._still_may(build_id, server_id):  # sending it can take long, and only now its secrets go there
                await self._not_given(build_id, None)
                return
            started = True
            try:
                await client.start(spec)
            except BuilderRefused as exc:
                if exc.status != 409:
                    raise
                for source, place in zip(spec.sources, places, strict=True):  # cleaned up there meanwhile
                    await self._send_code(client, spec, source, place)
                await client.start(spec)
        except RunnerRefused as exc:  # the runner has not got that commit: there the command says so itself, as ever
            log.warning("Build %s: its code could not be packed: %s", build_id, exc)
            if exc.status >= 500 and not failed:  # the runner's own trouble: once more
                await self._not_given(build_id, None, pack=True)
            else:
                await self._not_given(build_id, server_id, "Its code could not be packed for a build server.", code="it could not be packed")
        except BuilderRefused as exc:
            log.warning("Build server %s did not take build %s: %s", server_id, build_id, exc)
            await self._not_given(build_id, server_id, AGAIN["disk"] if exc.status == 507 else "Runs elsewhere: the build server did not take it.")
        except RunnerError as exc:
            log.info("Build %s: the line broke while it was handed over: %s", build_id, exc)
            if not started or isinstance(exc, RunnerUnavailable):
                await self._not_given(build_id, server_id if self.servers.connected(server_id) else None)  # connected: it does not take it, others may
            # else it may run there: the next look at that server tells (_follow)

    async def _still_may(self, build_id: int, server_id: int) -> bool:
        async with self._runs._sm() as s:
            b, server = await s.get(Build, build_id), await s.get(BuildServer, server_id)
            project = await s.get(Project, b.project_id) if b else None
            return server is not None and project is not None and build_service.enabled(project) and build_service.may_use(server, project)

    @staticmethod
    def _place(place: dict[str, Any]) -> dict[str, Any]:
        """Where the project's runner has the code (``BuildPlace``)."""
        where = {k: place[k] for k in ("train", "workspace") if place.get(k)}
        return {"commit": place["commit"], "folder": place["folder"] if "workspace" in where else None, **where}

    async def _describe(self, project_id: int, place: dict[str, Any], detached: bool) -> tuple[BuildSource, str]:
        """The source as the project's runner has it, with branches, tags and submodules; or why no server can have it."""
        found = await self._runs.runners.of(project_id).describe_build(BuildPlace(**self._place(place)))
        if detached:  # the runner would leave the branch before the check (TrainCheckSpec.clean_head)
            found.branch = ""
        return BuildSource(repository=place["repository"], folder=place["folder"], **found.model_dump(exclude={"problem"})), found.problem

    async def _send_code(self, client: Any, spec: BuildSpec, source: BuildSource, place: dict[str, Any]) -> None:
        """What the server lacks of the commit, of what the refs point at and of the submodules."""

        async def ask(objects: list[str], submodule: str = "") -> list[str]:
            return (await client.heads(BuildHeadsSpec(project=spec.project, repository=source.repository, commits=objects, submodule=submodule))).have

        codes: list[tuple[str, BuildCode]] = [("", source), *((x.path, x) for x in source.submodules)]
        there = await ask(list(dict.fromkeys(x for _, code in codes for x in code.wanted())))
        have, runner = set(there), self._runs.runners.of(spec.project)
        for submodule, code in codes:
            wanted = code.wanted()
            missing = [x for x in wanted if x not in have]
            if not missing:
                continue
            base = [*(x for x in wanted if x in have), *await ask([], submodule)] if submodule else there
            for known in ([base] if not base else [base, []]):  # a pack that did not fit what the server has: all of it
                pack = BuildPackSpec(**{**self._place(place), "commit": code.commit}, have=known[:MAX_OBJECTS], more=missing if known else wanted, submodule=submodule or None)
                try:
                    async with runner.pack_build(pack) as chunks:
                        await client.put_source(spec.id, spec.project, source.repository, code.commit, chunks, submodule)
                    break
                except BuilderRefused as exc:
                    if exc.status != 422 or not known:
                        raise
            have.update(wanted)

    async def _run_here(self, build_id: int) -> None:
        """The last resort: the project's runner runs it as it did before there were build servers. The real job takes
        the place of the one that only showed the build."""
        async with self._runs._sm() as s:
            b = await s.get(Build, build_id)
            project = await s.get(Project, b.project_id) if b else None
            if b is None or project is None or b.status != BuildStatus.PREPARING:
                return
            here = b.here
            try:
                if b.kind == build_service.AGENT:
                    pass  # its command waits for this and runs it (AgentBuilds.state)
                elif "train" in here:
                    credentials = await permissions.credentials(s, project)
                    await s.commit()
                    await self._runs.runners.of(project.id).check_train(
                        TrainCheckSpec(credentials=credentials, key=here["train"], id=b.key, command=b.command, clean_head=here.get("clean_head") or "")
                    )
                else:
                    agent = await s.get(Agent, here["agent"])
                    if agent is None:
                        await self._finish(s, b, "stopped", stop=build_service.CANCELLED, reason="Its agent is gone.")
                        return
                    await self._runs.launch(s, project, agent, here["command"], b.key)
            except (RunnerError, ServiceError) as exc:
                if "already exists" not in str(exc):  # else the app went down just after it started
                    log.info("Build %s did not start on the runner: %s", build_id, exc)
                    await s.rollback()
                    await self._not_given(build_id, None)
                    return
            await s.refresh(b)
            if b.status == BuildStatus.PREPARING:
                await self._began(s, b)

    # ------------------------------------------------------------------ following

    async def _all_lost(self, server_id: int) -> None:
        async with self._runs._sm() as s:
            for build_id in list(await s.scalars(select(Build.id).where(Build.server_id == server_id, Build.status.in_(ACTIVE_BUILDS)))):
                async with self._lock(build_id):
                    b = await s.get(Build, build_id, populate_existing=True)
                    if b is not None and b.server_id == server_id and b.status in ACTIVE_BUILDS and b.id not in self._giving and (not self.servers.connected(server_id) or self._is_silent(server_id)):
                        await self._fault(s, b, "lost")

    async def _compare(self, server_id: int) -> None:
        """What the server knows against the rows. Of a build that was never given to it nothing counts."""
        client = self.servers.client(server_id)
        asked = time.monotonic()
        self._silent.setdefault(server_id, asked)
        known: dict[str, BuildState] = await client.known()
        self._silent.pop(server_id, None)
        self._new.discard(server_id)
        async with self._runs._sm() as s:
            mine = (Build.server_id == server_id) & Build.status.in_(ACTIVE_BUILDS)
            rows = (await s.execute(select(Build.id, Build.key).where(or_(mine, Build.key.in_(list(known))) if known else mine))).all()
            await s.commit()
            for build_id, key in rows:
                async with self._lock(build_id):  # another server may have it too
                    try:
                        await self._compare_one(s, build_id, server_id, client, known.get(key), asked)
                    except RunnerError as exc:  # the project's runner or the server is away: with the next look
                        await s.rollback()
                        log.info("Build %s not followed: %s", build_id, exc)
        for key in known.keys() - {key for _, key in rows}:  # of a project or a repository that is gone
            await self._forget_there(server_id, key)

    async def _compare_one(self, s: AsyncSession, build_id: int, server_id: int, client: Any, state: BuildState | None, asked: float) -> None:
        b = await s.get(Build, build_id, populate_existing=True)
        if b is None or b.id in self._giving or self._given.get(b.id, -1e9) >= asked:  # what the server said may be from before
            return
        if state is None:
            if b.server_id != server_id or b.status not in ACTIVE_BUILDS:
                return
            if b.status == BuildStatus.PREPARING:
                await self._again(s, b, "")  # it never got there
            else:
                await self._fault(s, b, "lost")
        elif b.status == BuildStatus.DONE:
            await s.commit()
            await self._forget_there(server_id, b.key)
        elif b.server_id == server_id and self._overdue(b, state):
            await self._fault(s, b, "lost", state)
        elif b.server_id == server_id or await self._take_back(s, b, server_id, state):
            await self._went_on(s, b, client, state)
        else:
            await s.commit()
            await self._forget_there(server_id, b.key)

    def _overdue(self, b: Build, state: BuildState) -> bool:
        """The server says it goes on, long after it had to be over."""
        if state.end is not None:
            return False
        if b.status == BuildStatus.PREPARING:
            return time.monotonic() - self._given.setdefault(b.id, time.monotonic()) > PREPARING_SECONDS
        return bool(b.seconds and b.started_at) and (utcnow() - b.started_at).total_seconds() > b.seconds + OVERDUE_SECONDS

    async def _take_back(self, s: AsyncSession, b: Build, server_id: int, state: BuildState) -> bool:
        """A server taken for lost is back and still has the build. Nobody has it yet, or this one is done first: its
        result counts, and the other one stops. Else it is told to stop."""
        if b.on_runner or server_id not in (b.given or []) or not (b.status == BuildStatus.QUEUED and state.end in (None, "exited") or state.end == "exited"):
            return False
        server, project = await s.get(BuildServer, server_id), await s.get(Project, b.project_id)
        if server is None or project is None or not build_service.may_use(server, project):
            return False
        await s.commit()
        if b.server_id is not None:
            await self._forget_there(b.server_id, b.key)
        self._copied.pop(b.key, None)
        status = BuildStatus.RUNNING if state.phase != "preparing" else BuildStatus.PREPARING
        if not await self._set(s, b, Build.status != BuildStatus.DONE, server_id=server_id, server_name=server.name, reason="", status=status, started_at=b.started_at or utcnow(), log_no=Build.log_no + 1):
            return False
        self.agents.anew(b.key)
        await self._tell(s, b)
        return True

    async def _went_on(self, s: AsyncSession, b: Build, client: Any, state: BuildState) -> None:
        if state.phase == "preparing":
            if state.detail and b.reason != state.detail[:500]:
                await self._waits(s, b, state.detail[:500])
            return
        if state.end not in (None, "exited", "stopped"):
            await self._fault(s, b, state.end, state)
            return
        if b.status == BuildStatus.PREPARING and (state.phase == "running" or state.started_at):
            await self._began(s, b)
        complete = await self._copy(s, b, client, state)
        if state.end is None or not complete:
            return
        if state.end == "exited" and state.exit_code and await self._short_of_memory(s, b, client, state):
            return
        if state.end == "exited" and not self.agents.collected(b, b.server_id, state):
            return
        if state.started_at and state.finished_at:  # by its own clock, which may differ from this one
            took = min(max(state.finished_at - state.started_at, 0), LONGEST_SECONDS)
            b.started_at = utcnow() - timedelta(seconds=took)
        b.peak_memory_mb, b.cpu_seconds, b.grew_mb = state.peak_memory_mb, state.cpu_seconds, state.disk_mb
        if state.end == "exited":
            await self._finish(s, b, "exited", state.exit_code if state.exit_code is not None else 1)
        else:
            await self._finish(s, b, "stopped", stop=b.stop or build_service.LIMIT, reason="Stopped at its time limit.")

    async def _short_of_memory(self, s: AsyncSession, b: Build, client: Any, state: BuildState) -> bool:
        """A tool gave up for want of memory and nothing was killed for it, as far as the server knows. True: it runs
        again with more. After it had all there is, it is a failure of the code like any other."""
        output = await client.output(b.key, max(state.output_bytes - SIGN_BYTES, 0), SIGN_BYTES)
        had, most = await self._memory(s, await s.get(Project, b.project_id), b)
        if not build_service.short_of_memory(output.decode(errors="replace"), state.exit_code or 0, state.peak_memory_mb, had):
            return False
        if had >= most:
            b.fails = {k: v for k, v in b.fails.items() if k != "had"}  # memory was not it: the next one needs no more for it
            return False
        await s.commit()
        await client.forget(b.key)  # has to reach it: a result that is still there would count (_take_back)
        await self._fault(s, b, "memory", state)
        return True

    async def _began(self, s: AsyncSession, b: Build) -> None:
        """The command runs: from now on it takes time. A job of an agent counts from here too, not from the queue."""
        if not await self._set(s, b, Build.status == BuildStatus.PREPARING, status=BuildStatus.RUNNING, started_at=utcnow(), reason=self._kept(b)):
            return
        await s.execute(update(Job).where(Job.runner_id == b.key, Job.status == JobStatus.RUNNING).values(created_at=b.started_at))
        await s.commit()
        await self._tell(s, b)

    async def _follow_here(self, project_id: int) -> None:
        async with self._runs._sm() as s:
            await self._follow_on_runner(s, project_id)

    async def _follow_on_runner(self, s: AsyncSession, project_id: int) -> None:
        q = select(Build).where(Build.project_id == project_id, Build.on_runner, Build.kind != build_service.AGENT, Build.status.in_((BuildStatus.PREPARING, BuildStatus.RUNNING)))
        builds = [b for b in await s.scalars(q.execution_options(populate_existing=True)) if b.id not in self._giving]
        runner = self._runs.runners.of(project_id)
        await s.commit()
        states = await runner.job_status([b.key for b in builds if b.status == BuildStatus.RUNNING])
        for b in builds:
            state = states.get(b.key)
            await s.refresh(b)
            if b.status == BuildStatus.DONE or b.id in self._ending:
                continue
            if b.stop == build_service.CANCELLED:  # the app went down before that was through
                await runner.stop_job(b.key)
                await self._finish(s, b, "stopped", stop=b.stop, reason="Cancelled.")
                continue
            if b.status == BuildStatus.PREPARING:
                await self._again(s, b, "")
            elif state is None:  # the runner restarted: lost like any job of its own, and checked again by whoever waits
                await self._finish(s, b, "lost", reason="The project's runner restarted while it ran.")
            elif state.running:
                if b.seconds and not b.stop and (utcnow() - b.started_at).total_seconds() >= b.seconds and await runner.stop_job(b.key):
                    b.stop = build_service.LIMIT
                    await s.commit()
            elif b.stop:
                await self._finish(s, b, "stopped", stop=b.stop, reason="Stopped at its time limit.")
            else:
                await self._finish(s, b, "exited", state.exit_code if state.exit_code is not None else 1)

    # ------------------------------------------------------------------ its log on the project's runner

    async def _copy(self, s: AsyncSession, b: Build, client: Any, state: BuildState) -> bool:
        """New output goes into the log on the project's runner, without the values of secrets. Whole lines only, so none
        slips through in two halves. True: all of it is there."""
        read, length, rest = self._copied.get(b.key, (0, 0, b""))
        over = state.end is not None
        if read >= state.output_bytes and not (over and rest):
            return True
        project = await s.get(Project, b.project_id)
        redact = secret_service.redactor(secret_service.env(await permissions.secrets(s, project)))
        await s.commit()
        runner = self._runs.runners.of(b.project_id)
        for _ in range(COPY_ROUNDS):
            chunk = await client.output(b.key, read) if read < state.output_bytes else b""
            read = read + len(chunk) if chunk else state.output_bytes
            text = rest + chunk
            cut = len(text) if (over and read >= state.output_bytes) or len(text) > CARRY_BYTES and b"\n" not in text else text.rfind(b"\n") + 1
            text, rest = text[:cut], text[cut:]
            if text:
                data = redact(text.decode(errors="replace")).encode()
                try:
                    has = await runner.append_mirror(b.key, length, data)
                except RunnerRefused as exc:
                    if exc.status == 409:  # ended there already: the app went down before it wrote that down
                        return True
                    if exc.status != 404:
                        raise
                    await runner.mirror_job(b.key)  # the runner restarted: again from the beginning
                    self._copied.pop(b.key, None)
                    return False
                if has != length + len(data):
                    self._copied.pop(b.key, None)
                    return False
                length = has
            self._copied[b.key] = (read, length, rest)
            if read >= state.output_bytes:
                return True
        return False

    async def _new_log(self, b: Build) -> None:
        """It starts anew: so does its log."""
        self._copied.pop(b.key, None)
        self.agents.anew(b.key)
        if b.on_runner:
            return
        try:
            await self._runs.runners.of(b.project_id).append_mirror(b.key, 0, b"")
        except RunnerError as exc:
            log.info("Log of build %s not emptied: %s", b.id, exc)

    # ------------------------------------------------------------------ how it goes on, or ends

    @staticmethod
    async def _set(s: AsyncSession, b: Build, only: Any, **values: Any) -> bool:
        """Write to a build that may have moved on meanwhile (cancelled, its server removed). False: it has."""
        done = await s.execute(update(Build).where(Build.id == b.id, only).values(**values))
        await s.commit()
        await s.refresh(b)
        return bool(done.rowcount)

    @staticmethod
    def _queued(why: str) -> dict[str, Any]:
        return {"status": BuildStatus.QUEUED, "server_id": None, "server_name": "", "started_at": None, "on_runner": False, "reason": why}

    async def _again(self, s: AsyncSession, b: Build, why: str) -> None:
        await s.commit()
        await self._new_log(b)
        if build_service.no_local(b) and b.fails.get("code"):
            why = ""  # that it runs on the runner now: it ends instead (_hand_out)
        if not await self._set(s, b, Build.status != BuildStatus.DONE, **self._queued(why), log_no=Build.log_no + 1):
            return
        await self._tell(s, b)
        self.wake()

    async def _fault(self, s: AsyncSession, b: Build, end: str, state: BuildState | None = None) -> None:
        """The machine's fault, never the code's: it runs again, elsewhere if there is another server, at last on the
        project's runner (unless the project would rather wait)."""
        server = await s.get(BuildServer, b.server_id) if b.server_id else None
        project = await s.get(Project, b.project_id)
        falls_back = build_service.settings_of(project).fallback == "runner" or not build_service.enabled(project)
        fails = {**b.fails, end: int(b.fails.get(end) or 0) + 1}
        log.warning("Build %s on build server %s ended without a result: %s %s", b.id, b.server_id, end, state.detail if state else "")
        b.peak_memory_mb = max(b.peak_memory_mb, state.peak_memory_mb if state else 0)
        if end == "lost" and fails[end] >= MAX_LOST:
            fails["runner"] = True
        if end == "access":  # on every server
            fails["code"] = "git asks for a sign-in, which a build server does not have"
        if end == "memory":
            had, most = await self._memory(s, project, b)
            fails["had"] = max(had, int(b.fails.get("had") or 0))
            b.memory_mb = build_service.more_memory(had, b.peak_memory_mb, most) if had < most else had
            if had >= most:
                if not falls_back and not build_service.no_local(b):
                    b.fails = fails
                    await self._finish(s, b, "memory", reason=NO_MEMORY)
                    return
                fails["runner"] = True
        if server is not None:
            if end == "disk":
                b.disk_mb = max(b.disk_mb, state.disk_mb if state else 0)  # the next one makes that much room first
                self._avoid[b.id, server.id] = time.monotonic() + AVOID_SECONDS
            if end == "environment":
                server.broken = {**(server.broken or {}), str(project.id): build_service.fingerprint(project, server)}
                await s.commit()
                await self._environment_fails(s, project, b, server.id, state, falls_back)
            await s.commit()
            await self._forget_there(server.id, b.key)
        b.fails = fails
        await self._again(s, b, AGAIN.get(end, "Runs again."))

    async def _environment_fails(self, s: AsyncSession, project: Project, b: Build, server_id: int, state: BuildState | None, falls_back: bool) -> None:
        """The manager hears it once per image and setup script: only a change of one of them helps."""
        settings = build_service.settings_of(project)
        which = hashlib.sha256(json.dumps([settings.image, project.setup_script]).encode()).hexdigest()[:16]
        if (project.build_settings or {}).get("told") == which:
            return
        output = ""
        try:
            data = await self.servers.client(server_id).output(b.key, max((state.output_bytes if state else 0) - TAIL_BYTES, 0))
            output = secret_service.redactor(secret_service.env(await permissions.secrets(s, project)))(data.decode(errors="replace"))
        except RunnerError as exc:
            log.info("Output of build %s not read: %s", b.id, exc)
        await s.refresh(project)  # the server took its time to answer, the settings may be others by now
        project.build_settings = {**(project.build_settings or {}), "told": which}
        await s.commit()
        manager = await agent_service.get_manager(s, project.id)
        await inbox.push(s, manager.id, prompts.build_environment_fails(bool(settings.image), falls_back, (state.detail if state else "") + "\n" + output))
        if project.auto_wake_manager:
            await self._runs.request_wake(s, manager.id)

    async def _finish(self, s: AsyncSession, b: Build, end: str, exit_code: int | None = None, *, stop: str = "", reason: str = "", tell_job: bool = True) -> bool:
        """The one result of a build. False: it had one already. The job that shows it ends first, so its log is
        complete when somebody reads that it is over."""
        server_id, key = b.server_id, b.key
        code = exit_code if exit_code is not None else EXIT_CODES.get(stop, 1)
        await s.commit()
        mine = b.kind == build_service.AGENT
        if not b.on_runner or mine:
            try:
                await self._runs.runners.of(b.project_id).end_mirror(key, code)
            except RunnerRefused as exc:
                if exc.status == 404 and end == "exited" and not b.on_runner:  # the runner restarted: its log is copied once more
                    await self._runs.runners.of(b.project_id).mirror_job(key)
                    self._copied.pop(key, None)
                    return False
            except RunnerError:
                if stop not in (build_service.CANCELLED, build_service.NOWHERE) and not b.on_runner:
                    raise  # with the next look
        values = {"status": BuildStatus.DONE, "end": end, "exit_code": exit_code, "stop": stop, "finished_at": utcnow(), "reason": reason or self._kept(b)}
        if not await self._set(s, b, Build.status != BuildStatus.DONE, **values):
            return False
        self._copied.pop(key, None)
        self.agents.anew(key)
        self._later.pop(b.id, None)
        self._given.pop(b.id, None)
        for pair in [p for p in self._avoid if p[0] == b.id]:
            del self._avoid[pair]
        if server_id is not None:
            await self._forget_there(server_id, key)
        if tell_job and end != "exited" and not (b.on_runner and end == "lost"):
            await self._runs.build_without_result(s, b)
        await self._tell(s, b)
        if not mine:
            self._runs.wake_landing(b.repository_id)
        self.wake()
        return True

    async def cancel(self, s: AsyncSession, build: Build, by: str = "", *, tell_job: bool = True, why: str = "") -> None:
        """Ended at once, whatever it was doing; the server is told, and told again when it is back."""
        if build.status == BuildStatus.DONE:
            return
        await self._end_giving(build.id)
        await s.refresh(build)
        self._ending.add(build.id)
        try:
            await self._cancel(s, build, why or (f"Cancelled by {by}." if by else "Cancelled."), tell_job)
        finally:
            self._ending.discard(build.id)

    async def _cancel(self, s: AsyncSession, build: Build, why: str, tell_job: bool) -> None:
        if build.on_runner and build.kind != build_service.AGENT:  # an agent's command stops it when it hears of it
            build.stop = build_service.CANCELLED  # what ends now is no result of the code (_follow_on_runner)
            await s.commit()
            try:
                # False: only the job that shows it was there, nothing ran yet
                build.on_runner = await self._runs.runners.of(build.project_id).stop_job(build.key)
            except RunnerError as exc:
                build.stop = ""
                await s.commit()
                raise ServiceError(f"Could not stop the build: {exc}") from exc
        await self._finish(s, build, "stopped", stop=build_service.CANCELLED, reason=why, tell_job=tell_job)

    async def project_goes(self, s: AsyncSession, project_id: int) -> None:
        for build in list(await s.scalars(select(Build).where(Build.project_id == project_id, Build.status.in_(ACTIVE_BUILDS)))):
            try:
                await self.cancel(s, build, tell_job=False)
            except ServiceError as exc:
                log.info("Build %s of a project on its way out not stopped: %s", build.id, exc)

    async def _end_giving(self, build_id: int) -> None:
        if (task := self._giving.pop(build_id, None)) is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _forget_there(self, server_id: int, key: str) -> None:
        """Stop it there and drop it. If that does not reach the server, the next comparison finds it (_compare)."""
        if not self.servers.connected(server_id):
            return
        try:
            await self.servers.client(server_id).forget(key)
        except RunnerError as exc:
            self._new.add(server_id)
            log.info("Build server %s keeps build %s for now: %s", server_id, key, exc)

    @staticmethod
    async def _tell(s: AsyncSession, b: Build) -> None:
        bus.publish(b.project_id, "build.updated", await build_service.one_out(s, b))
