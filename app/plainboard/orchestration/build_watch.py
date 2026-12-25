"""Tells a project's manager that no build server is left for it, and that there is one again (#317).

Only for a project that builds on servers and had one it could use. What is known of it is in ``Project.build_watch``,
so a restart of the app forgets nothing and says nothing twice; the clocks run in memory and begin anew with the app,
as the servers need a moment to connect again. It takes ``GONE_SECONDS`` without any usable server, longer than a short
break of the line, a server's update or a restart. One that comes and goes is announced as back only after it stayed,
longer each time (``STEADY_SECONDS``), and before that its next loss is none."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import BuildServer, Project, utcnow
from ..services import agents as agent_service
from ..services import builds as build_service
from ..services import settings as settings_service
from . import inbox, prompts

if TYPE_CHECKING:
    from .builds import Builds

log = logging.getLogger(__name__)

LOOK_SECONDS = 10.0
GONE_SECONDS = 300.0
STEADY_SECONDS = (300.0, 3600.0, 6 * 3600.0)  # after the first, second and any further loss within ``LATELY``
LATELY = timedelta(days=1)


class BuildWatch:
    def __init__(self, builds: Builds) -> None:
        self._builds = builds
        self.looked = -1e9
        self._without: dict[int, tuple[float, datetime]] = {}  # project -> since when no server is usable (monotonic, and the time)
        self._with: dict[int, float] = {}  # project the manager was told about -> since when one is again (monotonic)

    async def look(self) -> None:
        if time.monotonic() - self.looked < LOOK_SECONDS:
            return
        self.looked = time.monotonic()
        async with self._builds._runs._sm() as s:
            projects = list(await s.scalars(select(Project).where(Project.build_settings.is_not(None))))
            servers = {x.id: x for x in await s.scalars(select(BuildServer).order_by(BuildServer.id))}
            for project in projects:
                try:
                    await self._look_at(s, project, servers)
                except Exception:
                    log.exception("Looking whether project %s has a build server failed", project.id)
                    await s.rollback()

    async def _look_at(self, s: AsyncSession, project: Project, servers: dict[int, BuildServer]) -> None:
        watch = project.build_watch or {}
        if not build_service.enabled(project):
            self._without.pop(project.id, None)
            self._with.pop(project.id, None)
            if watch:
                project.build_watch = {}
                await s.commit()
            return
        now = time.monotonic()
        state = self._builds.servers.state
        usable = [{"id": x.id, "name": x.name} for x in servers.values() if build_service.usable(x, project, state(x)[0])]
        if usable:
            self._without.pop(project.id, None)
            watch = {**watch, "servers": usable}
            if watch.get("told"):
                since = self._with.setdefault(project.id, now)
                if now - since >= STEADY_SECONDS[min(len(self._lately(watch)), len(STEADY_SECONDS)) - 1]:
                    await self._back(s, project, watch)
                    return
            if watch != project.build_watch:
                project.build_watch = watch
                await s.commit()
            return
        self._with.pop(project.id, None)
        if not watch.get("servers") or watch.get("told"):
            return
        began, since = self._without.setdefault(project.id, (now, utcnow()))
        if now - began >= GONE_SECONDS:
            await self._gone(s, project, watch, servers, since)

    @staticmethod
    def _lately(watch: dict) -> list[str]:
        """When the manager was told of a loss; at least the last one."""
        return [x for x in watch.get("losses") or [] if datetime.fromisoformat(x) >= utcnow() - LATELY] or [watch.get("told") or ""]

    async def _gone(self, s: AsyncSession, project: Project, watch: dict, servers: dict[int, BuildServer], since: datetime) -> None:
        gone = []
        for known in watch["servers"]:
            server = servers.get(known["id"])
            state = self._builds.servers.state(server)[0] if server else ""
            if why := build_service.why_not(server, project, state):
                gone.append((known["name"], why))
                if state == "away" and server.last_seen_at:
                    since = min(since, server.last_seen_at)  # it went while the app was down, too
        if not gone:
            return  # its environment fails there: the manager heard that, with the output
        now = utcnow()
        before = [x for x in watch.get("losses") or [] if datetime.fromisoformat(x) >= now - LATELY]
        project.build_watch = {**watch, "told": since.isoformat(), "losses": [*before, now.isoformat()]}
        falls_back = build_service.settings_of(project).fallback == "runner"
        slots = int(await settings_service.get(s, "builds_on_runner") or 0)
        manager = await agent_service.get_manager(s, project.id)
        await inbox.push(s, manager.id, prompts.no_build_server(gone, since, falls_back, slots, bool(before)))  # commits both
        self._without.pop(project.id, None)
        if project.auto_wake_manager:
            await self._builds._runs.request_wake(s, manager.id)

    async def _back(self, s: AsyncSession, project: Project, watch: dict) -> None:
        """Without a turn of its own: there is nothing to do about it."""
        project.build_watch = {**watch, "told": None}
        away = (utcnow() - datetime.fromisoformat(watch["told"])).total_seconds() - (time.monotonic() - self._with.pop(project.id))
        manager = await agent_service.get_manager(s, project.id)
        await inbox.push(s, manager.id, prompts.build_server_back([x["name"] for x in watch["servers"]], away))
