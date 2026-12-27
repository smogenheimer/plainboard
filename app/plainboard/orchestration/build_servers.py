"""The connected build servers (#299): their tunnels, what they said about themselves, and their state.

A build server's builder connects out like an external runner (api/build_servers.py, orchestration/tunnel.py),
but it is none: it has a token of its own kind, its client knows only the builder's routes, and no project is
routed to it. The queue (orchestration/builds.py) gives it builds.

After each connection it tests itself (Docker, disk, a tiny container) and gets nothing before that passed. One
that keeps dropping out is paused, longer each time (``FLAPS`` within ``FLAP_WINDOW``)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from typing import Any, TypeVar

import httpx
from plainboard_protocol.builds import AGENT_FEATURE, MIRROR_FEATURE, BuilderLimits, BuilderStatus, BuildHeads, BuildHeadsSpec, BuildsKnown, BuildSpec, BuildState
from plainboard_protocol.tunnel import CLOSE_REFUSED, CLOSE_REPLACED
from pydantic import BaseModel

from ..models import BuildServer, utcnow
from ..services.timing import duration
from . import build_answers as answers
from .runner_client import RunnerError, RunnerUnavailable, UpdateRefused, stage_update, unreachable
from .runners import Runners
from .tunnel import Tunnel, TunnelTransport

Model = TypeVar("Model", bound=BaseModel)

log = logging.getLogger(__name__)

FLAPS, FLAP_WINDOW = 3, 30 * 60  # so many drops within so many seconds: paused
PAUSE_FIRST, PAUSE_LONGEST = 10 * 60, 6 * 3600
PAUSES_FORGOTTEN = timedelta(days=1)  # after this without a pause the next one is short again
OUTPUT_CHUNK = 1024 * 1024
UPLOAD = httpx.Timeout(600, connect=10)
ANSWER_SECONDS, UPLOAD_SECONDS = 90.0, 2 * 3600.0  # for a whole answer, however it trickles


class BuilderRefused(RunnerError):
    """The builder answered, but did not take it. ``status``: its answer."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


class BuilderClient:
    """What the app asks of a builder. RunnerUnavailable: nothing reached it; RunnerError: the line broke, or what
    came is no answer (build_answers.py)."""

    def __init__(self, transport: httpx.AsyncBaseTransport):
        self._client = httpx.AsyncClient(base_url="http://builder", timeout=httpx.Timeout(60, connect=10), transport=answers.Bounded(transport), headers={"accept-encoding": "identity"})

    async def _ask(self, method: str, path: str, seconds: float = ANSWER_SECONDS, **options: Any) -> httpx.Response:
        try:
            async with asyncio.timeout(seconds):
                resp = await self._client.request(method, path, **options)
        except TimeoutError as exc:
            raise RunnerError(f"The build server did not answer within {duration(seconds)}") from exc
        except httpx.ConnectError as exc:
            raise RunnerUnavailable(unreachable(exc)) from exc
        except httpx.HTTPError as exc:
            raise RunnerError(unreachable(exc)) from exc
        if resp.status_code >= 400:
            raise BuilderRefused(answers.text(resp.text), resp.status_code)
        return resp

    async def _read(self, model: type[Model], method: str, path: str, **options: Any) -> Model:
        resp = await self._ask(method, path, **options)
        try:
            return model.model_validate_json(resp.content)
        except ValueError as exc:
            raise RunnerError("The build server gave no proper answer") from exc

    async def set_limits(self, limits: BuilderLimits) -> None:
        await self._ask("PUT", "/limits", json=limits.model_dump(mode="json"))

    async def status(self) -> BuilderStatus:
        return answers.status(await self._read(BuilderStatus, "GET", "/status", timeout=20))

    async def heads(self, spec: BuildHeadsSpec) -> BuildHeads:
        return answers.heads(await self._read(BuildHeads, "POST", "/builds/heads", json=spec.model_dump(mode="json")))

    async def put_source(self, key: str, project: int, repository: int, commit: str, pack: AsyncIterator[bytes], submodule: str = "") -> None:
        await self._ask("PUT", f"/builds/{key}/source", params={"project": project, "repository": repository, "commit": commit, "submodule": submodule}, content=pack, timeout=UPLOAD, seconds=UPLOAD_SECONDS)

    async def start(self, spec: BuildSpec) -> BuildState:
        return answers.state(await self._read(BuildState, "POST", f"/builds/{spec.id}/start", json=spec.model_dump(mode="json")))

    async def known(self) -> dict[str, BuildState]:
        return answers.known(await self._read(BuildsKnown, "GET", "/builds", timeout=20))

    async def output(self, key: str, offset: int, limit: int = OUTPUT_CHUNK) -> bytes:
        return (await self._ask("GET", f"/builds/{key}/output", params={"offset": offset, "limit": limit}, extensions={"most": limit})).content

    async def results(self, key: str, offset: int, limit: int) -> bytes:
        return (await self._ask("GET", f"/builds/{key}/results", params={"offset": offset, "limit": limit}, extensions={"most": limit})).content

    async def stop(self, key: str) -> None:
        await self._ask("POST", f"/builds/{key}/stop")

    async def forget(self, key: str) -> None:
        await self._ask("DELETE", f"/builds/{key}")

    async def forget_project(self, project_id: int) -> None:
        await self._ask("DELETE", f"/projects/{project_id}", timeout=300, seconds=300)

    async def stage_update(self, data: bytes, sha256: str, commit: str) -> None:
        try:
            async with asyncio.timeout(600):
                await stage_update(self._client, data, sha256, commit)
        except TimeoutError as exc:
            raise RunnerError("The build server did not take the update in time") from exc

    async def restart_update(self, commit: str) -> None:
        await self._ask("POST", "/update/restart", json={"commit": commit}, timeout=30)

    async def aclose(self) -> None:
        await self._client.aclose()


class BuildServers:
    def __init__(self, runners: Runners) -> None:
        self._runners = runners
        self.tunnels: dict[int, Tunnel] = {}
        self.hello: dict[int, dict] = {}
        self.status: dict[int, BuilderStatus] = {}  # since it connected; none: not asked yet
        self.away_since: dict[int, float] = {}  # monotonic
        self.connected_at: dict[int, float] = {}
        self.update_problem: dict[int, str] = {}  # why it could not update itself
        self.updating: set[int] = set()  # about to restart for its update: that is no drop
        self._drops: dict[int, deque[float]] = {}
        self._clients: dict[int, Any] = {}
        self.make_client: Callable[[int], Any] = lambda server_id: BuilderClient(TunnelTransport(lambda: self.tunnels.get(server_id)))

    def client(self, server_id: int) -> Any:
        if server_id not in self._clients:
            self._clients[server_id] = self.make_client(server_id)
        return self._clients[server_id]

    def connected(self, server_id: int) -> bool:
        return (tunnel := self.tunnels.get(server_id)) is not None and not tunnel.closed

    def away_for(self, server_id: int) -> float:
        """Seconds since it left; 0 while it is connected."""
        if self.connected(server_id):
            return 0.0
        return time.monotonic() - self.away_since.setdefault(server_id, time.monotonic())

    def runner_ready(self, project_id: int) -> bool:
        """The project's runner is there and can pack code and show a build as a job (feature "builds"); the
        built-in one has the app's version."""
        runner_id = self._runners.runner_id(project_id)
        return self._runners.ready(project_id) and (runner_id is None or MIRROR_FEATURE in ((self._runners.hello.get(runner_id) or {}).get("features") or []))

    def takes_agents(self, server_id: int) -> bool:
        """Its builder is new enough for agents' own builds; else it will be soon (it updates itself)."""
        return AGENT_FEATURE in ((self.hello.get(server_id) or {}).get("features") or [])

    def state(self, server: BuildServer) -> tuple[str, str]:
        """The state, and what there is to say about it."""
        if server.paused_until is not None and server.paused_until > utcnow():
            return "paused", server.paused_reason
        if not self.connected(server.id):
            return "away", ""
        status = self.status.get(server.id)
        if status is None or not status.ready:
            return "testing", status.problem if status else ""
        if not server.enabled:
            return "draining", ""
        return "connected", self.update_problem.get(server.id, "")

    def attach(self, server_id: int, tunnel: Tunnel, hello: dict) -> None:
        if (old := self.tunnels.get(server_id)) is not None:
            old.close(CLOSE_REPLACED)
        self.tunnels[server_id], self.hello[server_id] = tunnel, hello
        self.status.pop(server_id, None)
        self.updating.discard(server_id)
        self.away_since.pop(server_id, None)
        self.connected_at[server_id] = time.monotonic()

    def detach(self, server_id: int, tunnel: Tunnel) -> bool:
        """False: a newer connection had replaced it already."""
        if self.tunnels.get(server_id) is not tunnel:
            return False
        del self.tunnels[server_id]
        self.status.pop(server_id, None)
        self.away_since[server_id] = time.monotonic()
        return True

    def dropped(self, server: BuildServer) -> bool:
        """It left by itself. True: once too often, so it is paused now (the caller commits)."""
        if server.id in self.updating:
            return False
        now = time.monotonic()
        drops = self._drops.setdefault(server.id, deque())
        drops.append(now)
        while drops and now - drops[0] > FLAP_WINDOW:
            drops.popleft()
        if len(drops) < FLAPS:
            return False
        if server.paused_until is not None and utcnow() - server.paused_until > PAUSES_FORGOTTEN:
            server.pauses = 0
        pause = min(PAUSE_FIRST * 2**server.pauses, PAUSE_LONGEST)
        server.pauses += 1
        server.paused_until = utcnow() + timedelta(seconds=pause)
        server.paused_reason = f"The connection broke off {len(drops)} times within {FLAP_WINDOW // 60} minutes. It gets no builds for {duration(pause)}."
        drops.clear()
        return True

    def forget(self, server_id: int) -> None:
        """Removed, or its token is no longer valid."""
        if (tunnel := self.tunnels.pop(server_id, None)) is not None:
            tunnel.close(CLOSE_REFUSED)
        for known in (self.hello, self.status, self.away_since, self.connected_at, self.update_problem, self._drops, self._clients):
            known.pop(server_id, None)
        self.updating.discard(server_id)

    async def aclose(self) -> None:
        for client in self._clients.values():
            if hasattr(client, "aclose"):
                await client.aclose()


__all__ = ["BuildServers", "BuilderClient", "BuilderRefused", "RunnerError", "RunnerUnavailable", "UpdateRefused"]
