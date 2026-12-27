"""Watches disk and memory without a model (see services/storage.py and services/cleanup.py).

Disk: it reads how full the agents' volume is (statvfs in the runner, no folder is measured for it),
every few minutes when it is high or grows fast, else once an hour, and keeps the samples in memory
for the trend. At the target, or when the forecast crosses it soon (fast growth), the project that
causes it gets a cleanup run of its own (orchestration/cleanup_run.py: a small model decides on the
project's candidates, the manager hears the result in his updates without a turn, also when it fails:
then it is tried again; a turn only to ask a member or the user about work only they can free). Nothing of a project
goes otherwise, except at the emergency level: then what is made again when needed, and the manager
hears exactly what. The look at the fill level waits for nothing: measuring, cleaning and telling run beside it
(``_start``), and the emergency measures nothing and goes folder by folder, because under load a measurement takes
longer than the disk needs to fill. Above the target the big shared tool caches are trimmed,
oldest entries first, and the managers of the projects that use them hear it. Memory: servers nobody opened for long are stopped.

Build outputs no process uses go also while their agents work (``_sweep``): hourly those untouched for a few hours; above the
target, before any notice, also younger ones and installed dependencies, the biggest first, until the disk is well below it.
Those in the clones of the landing checks keep checks fast, so they go later (``storage.TRAIN_IDLE``).

The target is a ceiling, not a budget: a regular cleanup keeps the disk small whatever its level (``_regular``). Daily: old
job logs, cache files unused for a month, temp leftovers untouched for days, the big shared tool caches trimmed, and of each
project what is safe and untouched for a while (build outputs of idle agents, extra work folders without own work, removed
agents' folders). After an assignment ended: that agent's extra work folders without own work. Never what is unsure, busy
or kept; each manager hears what of his project went (and what is unsure) without a turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Literal

from plainboard_protocol import SCRATCH, CandidatesSpec, CleanedItem, CleanupFolder, CleanupResult, CleanupSpec, DeleteSpec, MachineUsage, TrimSpec
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..config import get_config
from ..models import Agent, Assignment, Job, JobStatus, Project, Repository, utcnow
from ..services import cleanup as cleanup_service
from ..services import flow_log
from ..services import jobs as job_service
from ..services import board as board_service
from ..services import preview as preview_service
from ..services import docs_questions, retention
from ..services import support as support_service
from ..services import scratchpad as scratchpad_service
from ..services import settings as settings_service
from ..services import storage
from ..services import tool_details
from ..services.util import format_bytes
from . import inbox
from .cleanup_run import CleanupRuns, Order, need
from .run_manager import RunManager
from .runner_client import RunnerError

log = logging.getLogger(__name__)



def _on(runner_id: int | None):
    return Project.runner_id.is_(None) if runner_id is None else Project.runner_id == runner_id


DETAILS_EVERY = timedelta(days=1)  # tool messages past their limit are trimmed this often
BUSY = ["a cleanup runs already"]  # the runner's answer while it does another one
MEASURE_EVERY = 3600  # folder sizes are measured again this often while the disk is high (else every 6 h)


@dataclass
class _Round:
    """One round of the emergency: how much is left to free, counted from what its steps deleted (the file system can
    say it seconds late)."""

    total: int
    used: int
    target: float
    began: float  # time.monotonic() of the look it counts from
    result: CleanupResult = field(default_factory=CleanupResult)
    blocked: bool = False  # a folder or the runner was taken, or a step failed or hangs: again soon
    over: bool = False

    @property
    def need(self) -> int:
        return 0 if self.over else cleanup_service.need(self.total, self.total - self.used, self.target)

    def add(self, result: CleanupResult) -> None:
        self.used = max(0, self.used - result.freed)
        if result.skipped == BUSY:
            self.blocked = True
            return
        self.result.skipped += result.skipped
        if result.items:  # the trimmed caches are logged on their own
            self.result.items += result.items
            self.result.freed += result.freed


class CleanupWatcher:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], runs: RunManager, interval: float):
        self._sm = sessionmaker
        self._runs = runs
        self._interval = interval
        self._task: asyncio.Task[None] | None = None
        # Per runner (None: the built-in one), each watched for itself: its disk, its growth, its cleanups.
        self._measures: dict[int | None, list[tuple[float, dict[str, int]]]] = {}  # the last two folder measurements: who grows
        self._emergency_after: dict[int | None, datetime] = {}  # not again before
        self._emergency_told: dict[int | None, datetime] = {}
        self._tasks: dict[tuple[str, int | None], asyncio.Task[None]] = {}  # what the looks started, by kind and runner
        # Agent folders where what no process uses went just now: when (time.monotonic) and how much. Not again in the same round.
        self._emptied: dict[str, tuple[float, int]] = {}
        self._steps: set[asyncio.Task[None]] = set()  # the emergency's deletions; one that hangs outlives its round
        self._trim_at: dict[int | None, datetime] = {}
        self._details_at: datetime | None = None
        self.cleanups = CleanupRuns(runs)
        self._regulars: dict[int | None, asyncio.Task[None]] = {}  # the regular cleanup per runner, in the background
        self._ended_since: dict[int | None, datetime] = {}  # assignments ended after this were cleaned up after
        self._named: dict[int, set[str]] = {}  # project -> unsure paths its manager heard of from the daily cleanup
        self._sweep_at: dict[int | None, datetime] = {}  # the last sweep of unused build outputs per runner

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="cleanup")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)  # its database connection is back before the engine goes
        tasks = [*self._regulars.values(), *self._tasks.values(), *self._steps]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.cleanups.stop()

    def _start(self, kind: str, runner_id: int | None, work: Callable[[], Awaitable[None]]) -> None:
        """Run it beside the look at the fill level, which waits for nothing (under load a measurement takes for ever);
        one of a kind at a time per runner."""
        key = (kind, runner_id)
        if (task := self._tasks.get(key)) is not None and not task.done():
            return

        async def run() -> None:
            try:
                await work()
            except Exception:
                log.exception("Cleanup watcher: %s on runner %s failed", kind, runner_id)

        self._tasks[key] = asyncio.create_task(run(), name=f"cleanup-{kind}-{runner_id}")

    def _runs_now(self, kind: str, runner_id: int | None) -> bool:
        task = self._tasks.get((kind, runner_id))
        return task is not None and not task.done()

    async def wait_regular(self) -> None:
        """Until the regular cleanups started are over (tests)."""
        await asyncio.gather(*self._regulars.values(), return_exceptions=True)

    async def _loop(self) -> None:
        while True:
            wait = min(storage.ALERT_SECONDS, self._interval)
            try:
                wait = await self.look()
            except Exception:
                log.exception("Cleanup tick failed")
            await asyncio.sleep(wait)

    async def tick(self, now: datetime | None = None) -> float:
        """One look, and until what it started is done, but for the regular cleanup (tests)."""
        wait = await self.look(now)
        while running := [t for t in self._tasks.values() if not t.done()]:
            await asyncio.gather(*running)
        return wait

    async def look(self, now: datetime | None = None) -> float:
        """How full every connected runner's disk is; what follows from it runs beside. The seconds until the next look."""
        now = now or utcnow()
        async with self._sm() as s:
            settings = await settings_service.get_all(s)
        self._start("housekeeping", None, lambda: self._housekeeping(settings, now))
        hub = self._runs.runners
        # without a runner only the retention above
        ids = [] if self._runs.runnerless else [r for r in hub.in_use() if hub.connected(r)]
        waits = [self._interval]
        for runner_id, wait in zip(ids, await asyncio.gather(*(self._look(r, hub.client(r), settings, now) for r in ids), return_exceptions=True), strict=True):
            if isinstance(wait, BaseException):
                log.error("Disk of runner %s not looked at", runner_id, exc_info=wait)
                wait = storage.ALERT_SECONDS
            waits.append(wait)
        return min(waits)

    async def _housekeeping(self, settings: dict, now: datetime) -> None:
        async with self._sm() as s:
            await scratchpad_service.purge(s, now)  # archived scratchpads past their retention
        if self._details_at is None or now - self._details_at >= DETAILS_EVERY:
            self._details_at = now
            await self._tool_details(settings, now)
            await self._retention(now)
            try:
                async with self._sm() as s:
                    await docs_questions.purge(s, now)  # visitors' questions past their doc site's retention (#225)
            except Exception:
                log.exception("Doc question retention failed")
            try:
                async with self._sm() as s:
                    await support_service.purge(s, now)  # support agents' messages and requests past their retention (#256)
            except Exception:
                log.exception("Support retention failed")

    async def _tool_details(self, settings: dict, now: datetime) -> None:
        """Tool details past their limit become a preview; each project's manager hears it once, not woken."""
        async with self._sm() as s:
            found = await tool_details.trim(s, now)
            kept = tool_details.days(settings)
            for project_id, (count, size) in found.items():
                manager = await s.scalar(select(Agent).where(Agent.project_id == project_id, Agent.is_manager))
                if manager is not None:
                    await inbox.push(s, manager.id, tool_details.notice(count, size, kept))
        if found:
            log.info("Trimmed tool details of %d messages (%d bytes)", sum(n for n, _ in found.values()), sum(b for _, b in found.values()))

    async def _retention(self, now: datetime) -> None:
        """Files of done tickets past their project's retention go (services/retention.py), also the copies on
        external runners; each project's manager hears it in one line, not woken."""
        try:
            async with self._sm() as s:
                found = await retention.purge(s, now)
                for project_id, due in found.items():
                    manager = await s.scalar(select(Agent).where(Agent.project_id == project_id, Agent.is_manager))
                    if manager is not None:
                        project = await s.get(Project, project_id)
                        days, default = due[0].attachment.purged_after_days, project.attachment_retention_days is None
                        await inbox.push(s, manager.id, retention.notice(len(due), sum(d.attachment.size for d in due), days, default))
                    for task_id in {d.attachment.task_id for d in due}:
                        await board_service.publish_task_id(s, task_id)
        except Exception:
            log.exception("Attachment retention failed")
        hub = self._runs.runners
        for runner_id in hub.in_use():
            if runner_id is None or not hub.connected(runner_id):
                continue  # the built-in runner reads the app's uploads volume; one away gets it at the next run
            async with self._sm() as s:
                names = await retention.purged_names(s, list(await s.scalars(select(Project.id).where(_on(runner_id)))))
            if names:
                try:
                    await hub.client(runner_id).delete_uploads(names)
                except RunnerError as exc:
                    log.warning("Deleted attachments not removed on runner %s: %s", runner_id, exc)

    async def _look(self, runner_id: int | None, client: Any, settings: dict, now: datetime) -> float:
        try:
            machine = await client.usage()
        except RunnerError as exc:
            log.warning("Disk of runner %s not read: %s", runner_id, exc)
            return min(storage.ALERT_SECONDS, self._interval)
        read = time.monotonic()
        volume = cleanup_service.workspace_volume(machine, get_config().workspaces_root)
        forecast = None
        if self._runs.gate.drains:
            self._start("gap", None, self._runs.gate.idle)  # members who went idle: their build outputs waiting for a gap go now
        if volume is not None and volume.total > 0:
            f = forecast = storage.trend(runner_id).add(now, volume.total, volume.free)
            self._keep_measure(runner_id, machine)
            after = self._emergency_after.get(runner_id)
            if settings["cleanup"] and f.percent >= storage.limit(settings, "storage_emergency_percent") and (after is None or now >= after):
                self._start("emergency", runner_id, lambda: self._emergency(runner_id, client, f, machine, settings, now, read))
            if not self._runs_now("emergency", runner_id):
                self._start("disk", runner_id, lambda: self._disk(runner_id, client, f, machine, settings, now))
        if settings["cleanup"] and cleanup_service.memory_short(machine, settings):
            self._start("memory", runner_id, lambda: self._memory(runner_id, client, now))
        if settings["cleanup"] and volume is not None:
            self._start("regular", runner_id, lambda: self._regular(runner_id, client, settings, now))
        return storage.next_check(forecast, settings, self._interval)

    def _keep_measure(self, runner_id: int | None, machine: MachineUsage) -> None:
        kept = self._measures.get(runner_id, [])
        if machine.measured_at is not None and (not kept or kept[-1][0] != machine.measured_at):
            self._measures[runner_id] = [*kept, (machine.measured_at, {f.path: f.bytes for f in machine.folders})][-2:]

    async def _disk(self, runner_id: int | None, client: Any, f: storage.Forecast, machine: MachineUsage, settings: dict, now: datetime) -> None:
        """Below the emergency level (or between its rounds): shared caches, unused build outputs, then the notices. It may
        take long (the sizes): the fill level is looked at meanwhile (``look``)."""
        target = storage.limit(settings, "storage_notify_percent")
        soon = f.hours_to(target)
        watching = f.percent >= target - storage.WATCH_BELOW or (soon is not None and soon <= storage.WATCH_HOURS)
        if watching and machine.measured_at is not None and now.timestamp() - machine.measured_at > MEASURE_EVERY:
            with contextlib.suppress(RunnerError):
                await client.usage(measure=True)  # fresh folder sizes for the next notice: who grows
        at = self._trim_at.get(runner_id)
        if settings["cleanup"] and f.percent >= target and (at is None or now - at >= storage.TRIM_AGAIN):
            self._trim_at[runner_id] = now
            if freed := await self._trim(runner_id, client, f, machine, settings, now):
                f = storage.Forecast(f.total, max(0, f.used - freed), f.rate)
        at = self._sweep_at.get(runner_id)
        if settings["cleanup"] and f.percent >= target and (at is None or now - at >= storage.BUILD_HIGH_AGAIN):
            self._sweep_at[runner_id] = now
            if freed := await self._sweep(runner_id, client, f, settings, now):
                f = storage.Forecast(f.total, max(0, f.used - freed), f.rate)
        last = storage.last_notice(settings["storage_notices"], runner_id)
        if storage.closes(f, settings, last):
            async with self._sm() as s:
                await storage.close_last(s, runner_id)
            self.cleanups.forget()
            self._runs.gate.forget(runner_id)
            return
        reason = storage.notice_due(f, settings, last, now)
        if reason is not None:
            first = not last or bool(last.get("closed"))
            await self._notify(runner_id, client, reason, f, machine, settings, now, others=first)
        elif settings["cleanup"] and last and not last.get("closed") and (due := self.cleanups.retry_due(now)):
            await self._retry(runner_id, client, due, f, machine, settings)

    async def _retry(self, runner_id: int | None, client: Any, due: list[int], f: storage.Forecast, machine: MachineUsage, settings: dict) -> None:
        """The disk is still short and these projects' last cleanup run failed: another one."""
        async with self._sm() as s:
            try:
                found = await storage.listing(s, client, machine, runner_id=runner_id)
            except RunnerError as exc:
                log.warning("Cleanup candidates not listed: %s", exc)
                return
            for project in found.projects:
                if project.id in due:
                    growing = storage.growers(found, self._measures.get(runner_id, []), project.id)
                    await self._clean(s, project, "", growing, found, f, settings, first=False)

    async def _notify(self, runner_id: int | None, client: Any, reason: str, f: storage.Forecast, machine: MachineUsage, settings: dict, now: datetime, others: bool, before: str = "", wait: float | None = None) -> bool:
        """False: nobody heard it."""
        async with self._sm() as s:
            try:
                found = await storage.listing(s, client, machine, runner_id=runner_id, wait=wait)
            except RunnerError as exc:
                log.warning("Cleanup candidates not listed: %s", exc)
                return False
            main, why = storage.cause(found, self._measures.get(runner_id, []))
            if main is None:
                return False
            told = [main.name]
            measures = self._measures.get(runner_id, [])
            await self._clean(s, main, why, storage.growers(found, measures, main.id), found, f, settings, first=others or bool(before), before=before)
            if others:
                for project in found.projects:
                    size = storage.freeable(found, project.id)
                    if project.id != main.id and size >= storage.OTHERS_FROM:
                        context = f"Most of it comes from {main.name}; {format_bytes(size)} of your project could go."
                        await self._clean(s, project, context, storage.growers(found, measures, project.id), found, f, settings, first=True)
                        told.append(project.name)
            await storage.remember(s, "storage_notices", storage.notice_record(reason if not before else "emergency", f, now, told, settings, runner_id))
        return True

    async def _clean(self, s: AsyncSession, project: Project, context: str, growing: str, found: storage.Listing, f: storage.Forecast, settings: dict, first: bool, before: str = "") -> None:
        """A cleanup run of its own decides on the project's candidates; the manager hears the result without a turn.
        One at a time per project, and none when nothing new can go: then the manager hears it once, also without a turn,
        unless the disk is above the target and only a person can free the rest: then whom to ask about what, with a turn."""
        manager = await s.scalar(select(Agent).where(Agent.project_id == project.id, Agent.is_manager))
        if manager is None or self.cleanups.running(project.id):
            return
        items = self.cleanups.offer(found, project.id)
        visible = found.visible(project.id)
        unsure = [i for i in visible if i.candidate.safety == "unsure" and i.candidate.bytes >= storage.SMALL]
        asks = [i for i in visible if i.candidate.safety in ("unsure", "keep") and i.candidate.bytes >= storage.UNSURE_FROM]
        high = f.percent >= storage.limit(settings, "storage_notify_percent")
        head = f"Disk space: {storage.forecast_text(f, settings)}."
        if items:
            self.cleanups.start(Order(project.id, items, head, need(f, settings), found.busy, unsure, high, context, growing, asks[:10], found.machine, found))
        elif first:
            lines = [f"{before}\n" if before else "", f"{head} Nothing of your project can go now by the safety rules: no cleanup run.", context, growing]
            lines += storage.grouped(visible, project.id, found.busy, ("unsure", "keep"))
            new = self.cleanups.new_asks(project.id, asks[:10]) if high else []
            if new:
                lines.append("The disk is above the target and only a person can free the rest. Ask, nothing else to do (no cleanup by you):")
                lines += storage.ask_lines(new, project.id, found.busy)
            await inbox.push(s, manager.id, "\n".join(x for x in lines if x))
            if new:
                await self._runs.request_wake(s, manager.id)

    # --- the regular cleanup: the disk is kept small all the time, the target is only the ceiling -----------------

    async def _regular(self, runner_id: int | None, client: Any, settings: dict, now: datetime) -> None:
        """Daily, and after assignments ended, what is made again when needed goes, in the background (one at a time per runner)."""
        task = self._regulars.get(runner_id)
        if task is not None and not task.done():
            return
        key = "built-in" if runner_id is None else str(runner_id)
        last = (settings.get("storage_routine_at") or {}).get(key)
        try:
            daily = last is None or now - datetime.fromisoformat(last) >= storage.ROUTINE_EVERY
        except (TypeError, ValueError):
            daily = True
        since = self._ended_since.setdefault(runner_id, now)  # from the watcher's start: none before
        async with self._sm() as s:
            ended = set(await s.scalars(select(Assignment.agent_id).join(Project, Project.id == Assignment.project_id).where(Assignment.finished_at > since, _on(runner_id))))
            if daily:
                done = dict((await settings_service.get(s, "storage_routine_at")) or {})
                await settings_service.update(s, {"storage_routine_at": {**done, key: now.isoformat()}}, managed=True)
        self._ended_since[runner_id] = now
        at = self._sweep_at.get(runner_id)
        sweep = at is None or now - at >= storage.BUILD_EVERY
        if sweep:
            self._sweep_at[runner_id] = now
        if daily or ended or sweep:
            self._regulars[runner_id] = asyncio.create_task(self._regular_run(runner_id, client, daily, ended, now, settings if sweep else None), name=f"cleanup-regular-{key}")

    async def _regular_run(self, runner_id: int | None, client: Any, daily: bool, ended: set[int], now: datetime, sweep: dict | None = None) -> None:
        try:
            if sweep is not None:
                await self._sweep(runner_id, client, None, sweep, now)
            if ended:
                await self._after(runner_id, client, ended, now)
            if daily:
                await self._daily(runner_id, client, now)
        except asyncio.CancelledError:
            raise
        except RunnerError as exc:
            log.warning("Regular cleanup on runner %s failed: %s", runner_id, exc)
        except Exception:
            log.exception("Regular cleanup on runner %s failed", runner_id)

    async def _after(self, runner_id: int | None, client: Any, agent_ids: set[int], now: datetime) -> None:
        """Agents whose assignment ended and that are idle now: their extra work folders without own work go (worktrees,
        more clones, what is in the scratch folder); not the scratch folder itself, nor what is below ``storage.TINY``. The
        manager hears it without a turn from ``storage.SMALL`` freed, less only goes into the storage log. Only their folders are looked at, not the shared home."""
        root = get_config().workspaces_root.rstrip("/")
        async with self._sm() as s:
            projects = list(await s.scalars(select(Project).where(_on(runner_id)).order_by(Project.id)))
            busy = await cleanup_service.busy_agents(s)
            agents = [a for a in await s.scalars(select(Agent).where(Agent.id.in_(agent_ids))) if a.id not in busy]
            clones: dict[int, list[str]] = defaultdict(list)
            for pid, name in (await s.execute(select(Repository.project_id, Repository.name))).all():
                clones[pid].append(name)
            await s.commit()
        folders = cleanup_service.folders(projects, agents, busy, {}, [], root, {p.id: clones[p.id] for p in projects})
        if not folders:
            return
        found = await client.cleanup_candidates(CandidatesSpec(folders=folders, home=False))
        mine = [f.path.rstrip("/") + "/" for f in folders]
        kept = {m + SCRATCH for m in mine}  # the scratch folder itself stays (older runners offer it whole)
        paths = [
            c.path
            for c in found
            if c.what == "workdir" and c.safety == "safe" and c.bytes >= storage.TINY and c.path.rstrip("/") not in kept and any(c.path.startswith(m) for m in mine)
        ]
        if not paths:
            return
        async with self._sm() as s:
            result = await storage.checked(s, client, self._runs.gate, DeleteSpec(paths=paths, folders=folders))
        async with self._sm() as s:
            for agent in agents:
                project = next((p for p in projects if p.id == agent.project_id), None)
                if project is None:
                    continue
                prefix = f"{root}/{project.slug}/{agent.slug}/"
                went = [i for i in result.items if i.path.startswith(prefix)]
                if not went:
                    continue
                freed = sum(i.bytes for i in went)
                await flow_log.record(s, project.id, "storage.cleaned", agent_id=agent.id, level="after", freed=freed, items=[i.model_dump() for i in went[:40]])
                await storage.remember(s, "storage_cleanups", cleanup_service.record("after", now, 0, 0, CleanupResult(freed=freed, items=went), by=agent.name, project=project.name))
                if freed < storage.SMALL:  # only in the storage log
                    continue
                if (manager := await s.scalar(select(Agent).where(Agent.project_id == project.id, Agent.is_manager))) is not None:
                    await inbox.push(s, manager.id, storage.after_text(agent.name, went))
        log.info("Cleaned up after assignments: %d bytes", result.freed)

    async def _daily(self, runner_id: int | None, client: Any, now: datetime) -> None:
        """Whatever the disk: old job logs, cache files unused for a month and temp leftovers; the big shared tool caches
        trimmed; of each project what is safe and untouched (``storage.routine_items``). Each manager hears what of his
        project went and what is unsure (never deleted here), without a turn; the storage view keeps the whole."""
        root = get_config().workspaces_root.rstrip("/")
        machine = await client.usage()
        volume = cleanup_service.workspace_volume(machine, root)
        total, free = (volume.total, volume.free) if volume else (0, 0)
        whole = CleanupResult()
        base = await client.clean_up(CleanupSpec(level="soft", need=0, tmp_days=storage.TMP_DAYS))
        if base.skipped != BUSY:
            whole.items += base.items
            whole.freed += base.freed
        async with self._sm() as s:
            found = await storage.listing(s, client, machine, runner_id=runner_id)
        trimmed = await client.trim_caches(TrimSpec(need=storage.ROUTINE_TRIM, large=storage.TRIM_LARGE, keep=storage.TRIM_KEEP, folders=found.folders))
        whole.items += trimmed.items
        whole.freed += trimmed.freed
        went: dict[int, list[CleanedItem]] = {}
        unix = cleanup_service._unix(now)
        for project in found.projects:
            if items := storage.routine_items(found, project.id, unix):
                async with self._sm() as s:
                    result = await storage.checked(s, client, self._runs.gate, DeleteSpec(paths=[i.candidate.path for i in items], folders=found.folders), _users(items))
                went[project.id] = result.items
                whole.items += result.items
                whole.freed += result.freed
                whole.skipped += result.skipped
        async with self._sm() as s:
            for project in found.projects:
                mine = went.get(project.id, []) + [i for i in base.items if i.what == "tmp" and project.slug in i.path.rsplit("/", 1)[-1]]
                uses = [i for i in trimmed.items if any((p := cleanup_service.project_of(u, root, found.projects)) is not None and p.id == project.id for u in i.users)]
                named = self._named.setdefault(project.id, set())
                unsure = [i for i in storage.unsure_items(found, project.id) if i.candidate.path not in named]
                named.update(i.candidate.path for i in unsure)
                if not (mine or uses or unsure):
                    continue
                if mine or uses:
                    await flow_log.record(s, project.id, "storage.cleaned", level="routine", freed=sum(i.bytes for i in mine + uses), items=[i.model_dump() for i in (mine + uses)[:40]])
                if (manager := await s.scalar(select(Agent).where(Agent.project_id == project.id, Agent.is_manager))) is not None:
                    await inbox.push(s, manager.id, storage.routine_text(mine, uses, unsure, project.id, found.busy))
            if whole.freed:
                await storage.remember(s, "storage_cleanups", cleanup_service.record("routine", now, total, free, whole))
        log.info("Regular cleanup on runner %s freed %d bytes", runner_id, whole.freed)

    async def _sweep(self, runner_id: int | None, client: Any, f: storage.Forecast | None, settings: dict, now: datetime) -> int:
        """Build outputs no process uses right now go, also of members at work (``storage.sweep_items``): untouched for a few
        hours; with ``f`` (above the target) also younger ones, the biggest first, until ``BUILD_BELOW`` points below the target.
        The runner looks at each again right before. Each manager hears what of his project went, without a turn; the
        storage view keeps the whole. The bytes freed."""
        if not self._runs.runners.build_min_age(runner_id):
            return 0
        need = 0
        if f is not None:
            need = max(1, cleanup_service.need(f.total, f.total - f.used, storage.limit(settings, "storage_notify_percent") - storage.BUILD_BELOW))
        try:
            async with self._sm() as s:
                found = await storage.listing(s, client, runner_id=runner_id)
            now_unix = cleanup_service._unix(now)
            items = storage.sweep_items(found, now_unix, need)
            if not items:
                return 0
            ages = {i.candidate.path: storage.sweep_min_age(i.candidate, now_unix) for i in items}
            async with self._sm() as s:
                result = await storage.checked(s, client, self._runs.gate, DeleteSpec(paths=list(ages), folders=found.folders, unused=True, min_age_seconds=ages), _users(items))
        except RunnerError as exc:
            log.warning("Build outputs not swept on runner %s: %s", runner_id, exc)
            return 0
        if not result.items:
            return 0
        owner = {i.candidate.path: i.project_id for i in items}
        went: dict[int, list[CleanedItem]] = defaultdict(list)
        for item in result.items:
            if (pid := owner.get(item.path)) is not None:
                went[pid].append(item)
        volume = cleanup_service.workspace_volume(found.machine, get_config().workspaces_root)
        async with self._sm() as s:
            for project in found.projects:
                if mine := went.get(project.id):
                    freed = sum(i.bytes for i in mine)
                    await flow_log.record(s, project.id, "storage.cleaned", level="builds", freed=freed, items=[i.model_dump() for i in mine[:40]])
                    manager = await s.scalar(select(Agent).where(Agent.project_id == project.id, Agent.is_manager))
                    if manager is not None and freed >= storage.SMALL:
                        await inbox.push(s, manager.id, storage.sweep_text(mine, f.percent if f is not None else None, settings))
            await storage.remember(s, "storage_cleanups", cleanup_service.record("builds", now, volume.total if volume else 0, volume.free if volume else 0, result))
        log.info("Swept unused build outputs on runner %s: %d bytes", runner_id, result.freed)
        return result.freed

    async def _emergency(self, runner_id: int | None, client: Any, f: storage.Forecast, machine: MachineUsage, settings: dict, now: datetime, read: float) -> None:
        """Nearly full: delete what is made again when needed, down to the target, and say exactly what. Step by step, a few
        at once, without a listing or sizes measured before: old logs and cache files, removed agents' folders and build
        outputs of members idle for a day, the shared caches, then what no process uses in the folders where no turn or job
        runs. Each folder is looked at again right before and no turn or job starts there meanwhile; one that hangs or is
        taken holds up no other. Still nearly full: build outputs of members at work go in the gap before their next turn
        or job (``_drain``), never during one (#246). Again at the next look while it stays that full, after
        ``EMERGENCY_AGAIN`` if nothing could go."""
        root = get_config().workspaces_root
        async with self._sm() as s:
            projects = list(await s.scalars(select(Project).where(_on(runner_id)).order_by(Project.id)))  # on this runner
            agents = list(await s.scalars(select(Agent)))
            busy, locked = await cleanup_service.busy_agents(s), await cleanup_service.working_agents(s)
            folders = cleanup_service.folders(projects, agents, busy, await cleanup_service.last_turns(s), machine.folders, root, locked=locked)
        sizes = {x.path: x.bytes for x in machine.folders}  # earlier ones: only for the order
        clones = sorted(cleanup_service.train_folders(machine.folders), key=lambda x: -sizes.get(x.path, 0))
        folders.sort(key=lambda x: -sizes.get(x.path, 0))
        long = cleanup_service._unix(now) - storage.EMERGENCY_IDLE.total_seconds()
        free = f.total - f.used
        cleaning = _Round(f.total, f.used, storage.limit(settings, "storage_notify_percent"), read)

        async def shared() -> CleanupResult:
            return await client.clean_up(CleanupSpec(level="soft", need=cleaning.need, urgent=True))

        async def caches() -> CleanupResult:
            self._trim_at[runner_id] = now
            at = storage.Forecast(f.total, cleaning.used, f.rate)
            return CleanupResult(freed=await self._trim(runner_id, client, at, machine, settings, now, urgent=True))

        steps: list[Callable[[], Awaitable[CleanupResult]]] = [shared]
        steps += [partial(self._free, client, cleaning, x, "soft") for x in sorted(folders, key=lambda x: not x.orphan) if not x.busy and (x.orphan or x.idle_since <= long)]
        steps += [partial(self._free, client, cleaning, x, "soft") for x in clones]  # not checked for a day
        steps.append(caches)
        steps += [partial(self._free, client, cleaning, x, "hard") for x in sorted(folders, key=lambda x: x.busy) if not x.locked and not x.orphan]
        steps += [partial(self._free_clone, client, cleaning, x) for x in clones]
        sums: dict[int, int] = defaultdict(int)
        for path, size in sizes.items():
            if (project := cleanup_service.project_of(path, root, projects)) is not None:
                sums[project.id] += size
        main = max(projects, key=lambda p: (sums.get(p.id, 0), -p.id), default=None)

        async def record(result: CleanupResult) -> None:
            async with self._sm() as s:
                await self._log(s, result, projects, main, f, root)
                await storage.remember(s, "storage_cleanups", cleanup_service.record("emergency", now, f.total, free, result, project=main.name if main else ""))

        await self._work_off(cleaning, steps, record)
        result = cleaning.result
        after = storage.Forecast(f.total, cleaning.used, f.rate)
        log.warning("Emergency cleanup at %.0f %% freed %d bytes, now %.0f %%", f.percent, f.used - after.used, after.percent)
        if after.used >= f.used and not cleaning.blocked:
            self._emergency_after[runner_id] = now + storage.EMERGENCY_AGAIN
        if after.percent >= storage.limit(settings, "storage_emergency_percent"):
            waiting = [x for x in folders if x.locked and sizes.get(x.path, storage.SMALL) >= storage.SMALL and self._emptied_since(x.path, read) is None]
            self._drain(runner_id, client, waiting, agents, projects, after, settings)
        told = self._emergency_told.get(runner_id)
        first = told is None or now - told >= storage.EMERGENCY_TOLD
        if first or result.freed:
            await record(result)
        text = storage.emergency_text(result, f.percent, settings, after.percent)
        if first:
            self._emergency_told[runner_id] = now
            if after.percent >= cleaning.target and await self._notify(runner_id, client, "over", after, machine, settings, now, others=True, before=text, wait=storage.LIST_WAIT):
                return
        elif result.freed < storage.SMALL:
            return
        if main is not None:
            async with self._sm() as s:
                if (manager := await s.scalar(select(Agent).where(Agent.project_id == main.id, Agent.is_manager))) is not None:
                    await inbox.push(s, manager.id, text)  # done already: nothing for him to do, no turn
                if first:
                    await storage.remember(s, "storage_notices", storage.notice_record("emergency", after, now, [main.name], settings, runner_id))

    async def _work_off(self, cleaning: _Round, steps: list[Callable[[], Awaitable[CleanupResult]]], late: Callable[[CleanupResult], Awaitable[None]]) -> None:
        """The steps in their order, ``EMERGENCY_AT_ONCE`` at a time, until enough is free. After ``EMERGENCY_ROUND`` the
        round is over: what still runs goes on by itself (its folder stays closed) and is logged with ``late``."""
        left = iter(steps)

        async def worker() -> None:
            for step in left:
                if cleaning.need <= 0:
                    return
                try:
                    result = await step()
                    if not cleaning.over:
                        cleaning.add(result)
                    elif result.freed:
                        await late(result)
                except RunnerError as exc:
                    cleaning.blocked = True
                    log.warning("Emergency cleanup: a step failed: %s", exc)
                except Exception:
                    cleaning.blocked = True
                    log.exception("Emergency cleanup: a step failed")

        workers = [asyncio.create_task(worker(), name="cleanup-emergency-step") for _ in range(storage.EMERGENCY_AT_ONCE)]
        self._steps.update(workers)
        for task in workers:
            task.add_done_callback(self._steps.discard)
        _, hanging = await asyncio.wait(workers, timeout=storage.EMERGENCY_ROUND)
        cleaning.over = True
        cleaning.blocked |= bool(hanging)

    async def _free(self, client: Any, cleaning: _Round, x: CleanupFolder, level: Literal["soft", "hard"]) -> CleanupResult:
        """One agent's folder. ``soft``: of members idle for a day or removed ones; ``hard``: what no process uses, where no
        turn or job runs. A folder that waits for its gap has it now; what went in one since the round began does not go twice."""
        gate = self._runs.gate
        if gate.held(x.path):  # a turn starts there or something else deletes there
            cleaning.blocked = True
            return CleanupResult()
        async with gate.closed([x.path]):
            async with self._sm() as s:  # a last look: a turn or job may have started meanwhile
                used = await cleanup_service.busy_agents(s) if level == "soft" else await cleanup_service.working_agents(s)
                if x.path in await cleanup_service.agent_folders(s, used, get_config().workspaces_root):
                    return CleanupResult()
            if level == "hard":
                waited = x.path in gate.drains
                if waited:
                    await gate.drain(x.path)
                freed = self._emptied_since(x.path, cleaning.began)
                if waited or freed is not None:  # told on its own (``_drained``)
                    cleaning.used = max(0, cleaning.used - (freed or 0))
                    cleaning.blocked |= freed is None
                    return CleanupResult()
            result = await client.clean_up(CleanupSpec(level=level, need=max(1, cleaning.need), folders=[x], urgent=True))
            if level == "hard" and result.skipped != BUSY:
                self._emptied[x.path] = (time.monotonic(), result.freed)
            return result

    async def _free_clone(self, client: Any, cleaning: _Round, x: CleanupFolder) -> CleanupResult:
        """What no check uses in a clone of the landing checks. With few folders its soft step may still run: a short wait."""
        until = time.monotonic() + storage.CLONE_WAIT
        while self._runs.gate.held(x.path) and time.monotonic() < until:
            await asyncio.sleep(0.05)
        return await self._free(client, cleaning, x, "hard")

    def _emptied_since(self, folder: str, since: float) -> int | None:
        """The bytes that went there if what no process uses was deleted since then."""
        at, freed = self._emptied.get(folder, (0.0, 0))
        return freed if at > since else None

    def _drain(self, runner_id: int | None, client: Any, folders: list[CleanupFolder], agents: list[Agent], projects: list[Project], f: storage.Forecast, settings: dict) -> None:
        """Still nearly full after all else: what no process uses in the folders of members at work goes in the gap before
        their next turn or job: that start waits for it (``cleanup.Gate``), no work stops. Those idle now go at once. Each
        looks at the disk again first: below the target nothing goes."""
        root = get_config().workspaces_root
        target = storage.limit(settings, "storage_notify_percent")
        slugs = {p.id: p.slug for p in projects}
        by_folder = {f"{root.rstrip('/')}/{slugs[a.project_id]}/{a.slug}": a for a in agents if a.project_id in slugs}
        gate = self._runs.gate
        for x in folders:
            agent = by_folder.get(x.path)
            if agent is None or x.path in gate.drains:  # one waiting keeps its place: after a while a turn waits for it
                continue

            async def work(drain: cleanup_service.Drain, x: CleanupFolder = x, agent: Agent = agent) -> None:
                if self._emptied_since(x.path, drain.since) is not None:
                    return
                volume = cleanup_service.workspace_volume(await client.usage(), root)
                need = cleanup_service.need(volume.total, volume.free, target) if volume else 0
                if need <= 0:
                    return
                async with self._sm() as s:
                    if agent.id in await cleanup_service.working_agents(s, servers=False):  # a server: the runner keeps what it uses
                        return
                result = await client.clean_up(CleanupSpec(level="hard", need=need, folders=[x.model_copy(update={"locked": False})], urgent=True))
                if result.skipped != BUSY:
                    self._emptied[x.path] = (time.monotonic(), result.freed)
                if result.items:
                    await self._drained(agent, result, f, settings)

            gate.drains[x.path] = cleanup_service.Drain(agent.id, [x.path], work, runner_id)
        if gate.drains:
            log.warning("Near full on runner %s: build outputs of %d members at work go in their next gap", runner_id, len(gate.drains))
            self._start("gap", None, gate.idle)

    async def _drained(self, agent: Agent, result: CleanupResult, f: storage.Forecast, settings: dict) -> None:
        now = utcnow()
        async with self._sm() as s:
            await flow_log.record(s, agent.project_id, "storage.cleaned", agent_id=agent.id, level="gap", freed=result.freed, items=[i.model_dump() for i in result.items[:40]])
            await storage.remember(s, "storage_cleanups", cleanup_service.record("gap", now, f.total, f.total - f.used, result, by=agent.name))
            manager = await s.scalar(select(Agent).where(Agent.project_id == agent.project_id, Agent.is_manager))
            if manager is not None:
                await inbox.push(s, manager.id, storage.gap_text(agent.name, result.items, f.percent, settings))

    async def _trim(self, runner_id: int | None, client: Any, f: storage.Forecast, machine: MachineUsage, settings: dict, now: datetime, urgent: bool = False) -> int:
        """Above the target: shrink the big shared tool caches (oldest entries first) to a little below it; the managers of
        the projects whose clones use those tools hear what went. The bytes freed."""
        root = get_config().workspaces_root
        target = storage.limit(settings, "storage_notify_percent")
        async with self._sm() as s:
            projects = list(await s.scalars(select(Project).where(_on(runner_id)).order_by(Project.id)))  # on this runner
            agents = list(await s.scalars(select(Agent)))
            folders = cleanup_service.folders(projects, agents, await cleanup_service.busy_agents(s), await cleanup_service.last_turns(s), machine.folders, root)
        free = f.total - f.used
        spec = TrimSpec(need=cleanup_service.need(f.total, free, target - storage.CLOSE_BELOW), large=storage.TRIM_LARGE, keep=storage.TRIM_KEEP, folders=folders, urgent=urgent)
        try:
            result = await client.trim_caches(spec)
        except RunnerError as exc:
            log.warning("Shared caches not trimmed: %s", exc)
            return 0
        if not result.items:
            return 0
        by_project: dict[int, list[CleanedItem]] = defaultdict(list)
        for item in result.items:
            for pid in {p.id for u in item.users if (p := cleanup_service.project_of(u, root, projects)) is not None}:
                by_project[pid].append(item)
        async with self._sm() as s:
            await storage.remember(s, "storage_cleanups", cleanup_service.record("trim", now, f.total, free, result))
            for project in projects:
                if found := by_project.get(project.id):
                    await flow_log.record(s, project.id, "storage.cleaned", level="trim", freed=sum(i.bytes for i in found), items=[i.model_dump() for i in found])
                    manager = await s.scalar(select(Agent).where(Agent.project_id == project.id, Agent.is_manager))
                    if manager is not None:
                        await inbox.push(s, manager.id, storage.trim_text(found, f.percent, settings))
        log.info("Trimmed shared caches at %.0f %%: %d bytes", f.percent, result.freed)
        return result.freed

    async def _log(self, s: AsyncSession, result: CleanupResult, projects: list[Project], main: Project | None, f: storage.Forecast, root: str) -> None:
        """One work-log event per project whose folders were cleaned; caches and logs with the biggest project."""
        items: dict[int, list] = defaultdict(list)
        for item in result.items:
            project = cleanup_service.project_of(item.path, root, projects) or main
            if project is not None:
                items[project.id].append(item)
        for project_id, found in items.items():
            await flow_log.record(
                s,
                project_id,
                "storage.cleaned",
                level="emergency",
                freed=sum(i.bytes for i in found),
                freed_total=result.freed,
                free_before=f.total - f.used,
                total=f.total,
                items=[i.model_dump() for i in sorted(found, key=lambda i: -i.bytes)[:40]],
            )

    async def _memory(self, runner_id: int | None, client: Any, now: datetime) -> None:
        """Stop servers whose agent is idle and that nobody opened for ``SERVER_IDLE``. Only servers that
        answer on a port: a long job without one may be work someone waits for."""
        async with self._sm() as s:
            busy = await cleanup_service.busy_agents(s, jobs=False)
            here = set(await s.scalars(select(Project.id).where(_on(runner_id))))  # the other runners' memory is other machines'
            running = [j for j in await s.scalars(select(Job).where(Job.status == JobStatus.RUNNING, Job.assignment_id.is_(None))) if j.agent_id not in busy and j.project_id in here]
            if not running:
                return
            try:
                ports = await client.job_ports([j.runner_id for j in running])
            except RunnerError:
                return
            by_agent: dict[int, list[int]] = defaultdict(list)  # a backend behind a gateway is in use when the gateway is
            for job in running:
                by_agent[job.agent_id] += [p.port for p in ports.get(job.runner_id, [])]
            idle = cleanup_service.SERVER_IDLE.total_seconds()
            stopped: list[Job] = []
            for job in sorted(running, key=lambda j: j.created_at):
                if not ports.get(job.runner_id) or now - job.created_at < cleanup_service.SERVER_IDLE:
                    continue
                if not preview_service.unseen_for(idle, by_agent[job.agent_id], job.project_id):
                    continue
                if await self._runs.stop_job(s, job, settle=False):
                    stopped.append(job)
                    await inbox.push(s, job.agent_id, f"{job_service.label(job)} was stopped: memory was short and nobody had opened it for 12 hours. Start it again when it is needed.")
                    await flow_log.record(s, job.project_id, "storage.server_stopped", agent_id=job.agent_id, job=job.id, command=job.command[:200])
            if stopped:
                await settings_service.update(s, {"cleanup_servers_last": cleanup_service.stopped_record(now, stopped)}, managed=True)


def _users(items: list[storage.Item]) -> dict[str, set[int]]:
    return {i.candidate.path: i.users for i in items if i.users}
