"""Build servers (#299): machines that only build, who may use them, and which build runs next and where.

A server's builder connects out with a token of its own (orchestration/build_servers.py); check runs of the
projects that switched it on run there (orchestration/builds.py). The rights are looked at again when a build is
handed out: the server's (``BuildServer.share``: all projects, those the named people own, or named projects) and
the project's switch (``Project.build_settings``, off by default).

A server is the installation's (admins manage it) or a person's own (``BuildServer.owner_id``: they and admins do).
On a person's own their projects always may build. Any other project's code and released secrets would go to that
person's machine, so besides the sharing its owner has to choose the server (``chosen_servers`` in its settings).
Such a choice never outlives what it was made for: ``settle`` drops it once the server is no longer shared with the
project, and it goes when the project gets another owner. Sharing again needs a new choice.

``choose`` decides alone, without the database or a clock of its own: from what waits, what runs, what the
servers have free and how long each project built lately. It never looks at a number of builds, only at
memory and CPU. Every build it leaves waiting gets a reason a person understands."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from plainboard_protocol.builds import BuilderLimits
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import ACTIVE_BUILDS, Agent, Build, BuildServer, BuildStatus, Project, ProjectRole, Repository, Task, User, utcnow
from ..schemas import BuildOut, BuildServerCreated, BuildServerIn, BuildServerName, BuildServerOut, BuildServerUpdate, BuildSettingsIn, BuildSettingsOut
from . import permissions
from . import runners as runner_service
from . import users as user_service
from .errors import NotFound, ServiceError
from .ownership import require_holder

TOKEN_PREFIX = "pbb_"  # never a runner's (pbr_): neither token opens the other's socket
ARM = ("aarch64", "arm64")
MAX_OWN = 10  # servers of one person
# What a build is expected to need until the same command ran in the same repository.
DEFAULT_MEMORY_MB, DEFAULT_CPUS = 4096, 2.0
START_SHARE, MOST_START_MB = 0.25, 32 * 1024  # of the largest server, if that is more than the default
MIN_MEMORY_MB = 512
MEMORY_MARGIN = 1.2  # over the highest of the last days
MEMORY_DAYS = timedelta(days=4)  # longer than a weekend; after that an extreme run is forgotten
MEMORY_STEP = 4  # so many times what was not enough
LAST_RUNS = 5
RESERVE_MB, RESERVE_SHARE = 512, 0.05  # of a machine without a memory limit, left to its system
HALF_LIFE = 3600.0  # seconds after which build time counts half towards a project's share
USAGE_WINDOW = timedelta(hours=6)
RANK_STEP = 600.0  # a build that waited this much longer goes before one of the next more urgent kind
HOLD_AFTER = 600.0  # a build too big for what is free: after this no other takes the room it waits for
PLACED = 60.0  # counted for each build just started, so projects take turns

# Kinds, the most urgent first. ``AGENT``: what an agent starts itself (orchestration/agent_builds.py).
REPAIR, CHECK, PROMOTION, QUICK, AGENT = "repair", "check", "promotion", "quick_check", "agent"
RANK = {REPAIR: 0, CHECK: 1, PROMOTION: 1, QUICK: 1, AGENT: 2}

CANCELLED, LIMIT, NOWHERE = "cancelled", "limit", "no_server"  # Build.stop; NOWHERE: not on the runner (``no_local``), and no server can take it


# --- the project's side ---------------------------------------------------------------------


def settings_of(project: Project) -> BuildSettingsIn:
    return BuildSettingsIn.model_validate(project.build_settings or {})


def enabled(project: Project) -> bool:
    """The project's switch. Costs no query: whoever asks has the project."""
    return bool((project.build_settings or {}).get("enabled"))


def foreign(server: BuildServer, project: Project) -> bool:
    """Another person's machine: neither the installation's nor the project's owner's."""
    return server.owner_id is not None and server.owner_id != project.owner_id


def chosen(project: Project) -> list[int]:
    return (project.build_settings or {}).get("chosen_servers") or []


def may_use(server: BuildServer, project: Project) -> bool:
    return offered(server, project) and (not foreign(server, project) or server.id in chosen(project))


def offered(server: BuildServer, project: Project) -> bool:
    """Whether the server is shared with the project. ``people``: the projects those people own. A person's own is
    always there for their projects, and for no others once an admin switched the person off."""
    if server.owner is not None:
        if not foreign(server, project):
            return True
        if not server.owner.enabled:
            return False
    if server.share == "people":
        return project.owner_id is not None and project.owner_id in (server.user_ids or [])
    if server.share == "projects":
        return project.id in (server.project_ids or [])
    return server.share == "all"


def fingerprint(project: Project, server: BuildServer) -> str:
    """What the environment of the project's builds on this server is made from: where it failed, the server
    is used again once one of these changed."""
    image = settings_of(project).image
    return hashlib.sha256(json.dumps([image, project.setup_script, server.version]).encode()).hexdigest()[:16]


def broken(project: Project, server: BuildServer) -> bool:
    return (server.broken or {}).get(str(project.id)) == fingerprint(project, server)


def arch_ok(project: Project, server: BuildServer) -> bool:
    return (server.machine or {}).get("arch", "") not in ARM or settings_of(project).arm


def memory_of(server: BuildServer) -> int:
    """What builds may use together: the limit, or the machine less a small reserve."""
    machine = int((server.machine or {}).get("memory_mb") or 0)
    limit = (server.limits or {}).get("memory_mb")
    most = max(machine - max(RESERVE_MB, int(machine * RESERVE_SHARE)), 0)
    return min(limit, most) if limit and machine else limit or most


def cpus_of(server: BuildServer) -> float:
    machine = float((server.machine or {}).get("cpus") or 0)
    limit = (server.limits or {}).get("cpus")
    return min(limit, machine) if limit and machine else limit or machine or 1.0


async def settings_out(session: AsyncSession, hub, project: Project) -> BuildSettingsOut:
    """``hub``: the app's ``BuildServers``."""
    shown = [s for s in await _all(session) if offered(s, project)]
    servers = [s for s in shown if may_use(s, project)]
    states = {s.id: hub.state(s)[0] for s in shown}
    reason = ""
    if not hub.runner_ready(project.id):
        reason = "The runner of this project is not connected or too old for builds on build servers. Its checks run on it as before."
    elif not shown:
        reason = "No build server is shared with this project. Its owner can add one of their own, or an admin shares one."
    elif not servers:
        reason = "Only other people's build servers are shared with this project. Its owner has to choose one first."
    elif not (fitting := [s for s in servers if arch_ok(project, s)]):
        reason = "Only ARM servers are shared with this project, and it does not allow them."
    elif all(broken(project, s) for s in fitting):
        reason = "The image or setup script of this project fails on the build servers. They are used again once one of them changes."
    elif all(states[s.id] != "connected" for s in fitting):
        reason = "None of its build servers is ready right now."
    names = [
        BuildServerName(id=s.id, name=s.name, state=states[s.id], owner_name=s.owner.name if s.owner else "", foreign=foreign(s, project), chosen=foreign(s, project) and s.id in chosen(project))
        for s in shown
    ]  # fmt: skip
    return BuildSettingsOut(**settings_of(project).model_dump(exclude={"chosen_servers"}), chosen_servers=[s.id for s in names if s.chosen], servers=names, servers_reason=reason)


# --- a project whose last build server is gone ------------------------------------------------


def usable(server: BuildServer, project: Project, state: str) -> bool:
    """Could the project's builds go there now, apart from how full it is?"""
    return state == "connected" and may_use(server, project) and arch_ok(project, server) and not broken(project, server) and project.id not in (server.forget or [])


def why_not(server: BuildServer | None, project: Project, state: str) -> str:
    """Why the project can't build there any more, as far as it may know: how a server is only while it is shared with it.
    Empty: its environment fails there, which the manager hears with the output."""
    if server is None:
        return "it was removed or is no longer shared with this project"
    if not offered(server, project):
        return "it is no longer shared with this project"
    if not may_use(server, project):
        return "it belongs to somebody else and is not chosen in this project's settings any more"
    if not arch_ok(project, server):
        return "it is an ARM server, which this project's settings do not allow"
    if broken(project, server):
        return ""
    if not server.enabled:
        return "it was switched off"
    if state == "paused":
        return "it is paused, because its connection kept breaking off"
    return "it is offline" if state == "away" else "it is connected, but not ready to build"


async def _choose(session: AsyncSession, project: Project, ids: list[int], user: User | None) -> list[int]:
    """Other people's servers the project may use from now on. A further one is its owner's call (or an admin's):
    whoever only has the role could hand its code and secrets to a machine of their own."""
    before = chosen(project)
    shown = {s.id: s for s in await _all(session) if offered(s, project)}
    if unknown := [i for i in ids if i not in shown and i not in before]:
        raise ServiceError(f"Build server {unknown[0]} is not shared with this project.")
    ids = [i for i in dict.fromkeys(ids) if i in shown and foreign(shown[i], project)]
    if set(ids) - set(before):
        require_holder(project, user, "let it build on another person's build server")
    return ids


async def save_settings(session: AsyncSession, project: Project, data: BuildSettingsIn, user: User | None) -> None:
    names = list(dict.fromkeys(data.secrets))
    known = {s.name for s in await permissions.secrets(session, project)}
    stored = set(settings_of(project).secrets)  # one deleted since is dropped without a word, only new ones are refused
    if unknown := [n for n in names if n not in known and n not in stored]:
        raise ServiceError(f"This project has no secret named {unknown[0]}.")
    ids = chosen(project) if data.chosen_servers is None else await _choose(session, project, data.chosen_servers, user)
    project.build_settings = data.model_copy(update={"secrets": [n for n in names if n in known], "chosen_servers": ids}).model_dump()
    await session.commit()


# --- servers --------------------------------------------------------------------------------


async def _all(session: AsyncSession) -> list[BuildServer]:
    return list(await session.scalars(select(BuildServer).order_by(BuildServer.name, BuildServer.id)))


async def get(session: AsyncSession, server_id: int) -> BuildServer:
    server = await session.get(BuildServer, server_id)
    if server is None:
        raise NotFound("Build server not found")
    return server


async def managed(session: AsyncSession, server_id: int, user: User | None) -> BuildServer:
    """The server, if ``user`` may change it: its owner or an admin. For anyone else it does not exist."""
    server = await get(session, server_id)
    if user is None or not (user.is_admin or server.owner_id == user.id):
        raise NotFound("Build server not found")
    return server


async def owned(session: AsyncSession, user_id: int) -> list[int]:
    return list(await session.scalars(select(BuildServer.id).where(BuildServer.owner_id == user_id)))


async def authenticate(session: AsyncSession, token: str) -> BuildServer | None:
    if not token.startswith(TOKEN_PREFIX):
        return None
    return await session.scalar(select(BuildServer).where(BuildServer.token_hash == runner_service._hash(token)))


def _new_token() -> str:
    return TOKEN_PREFIX + runner_service.new_token().removeprefix(runner_service.TOKEN_PREFIX)


async def _shared_with(session: AsyncSession, table: type, ids: list[int], stored: Iterable[int] = ()) -> list[int]:
    ids = list(dict.fromkeys(ids))
    known = set(await session.scalars(select(table.id).where(table.id.in_(ids)))) if ids else set()
    if unknown := [i for i in ids if i not in known and i not in stored]:
        raise NotFound(f"Not found: {unknown[0]}")
    return [i for i in ids if i in known]


async def _people(session: AsyncSession, owner: User | None, ids: list[int], stored: Iterable[int] = ()) -> list[int]:
    return [i for i in await _shared_with(session, User, ids, stored) if owner is None or i != owner.id]


async def _works_in(session: AsyncSession, user: User) -> set[int]:
    """The projects somebody can share a server with by name: those they work in (a viewer does not), an admin all."""
    return {i for i, role in (await user_service.roles(session, user)).items() if role != ProjectRole.VIEWER}


async def _projects(session: AsyncSession, owner: User | None, ids: list[int], stored: Iterable[int] = ()) -> list[int]:
    known = await _shared_with(session, Project, ids, stored)
    if owner is None:
        return known
    mine = await _works_in(session, owner)
    if unknown := [i for i in known if i not in mine and i not in stored]:
        raise NotFound(f"Not found: {unknown[0]}")
    return [i for i in known if i in mine]


def _share(owner: User | None, share: str | None) -> str:
    if share == "private" and owner is None:
        raise ServiceError("A build server of the installation belongs to nobody: share it with projects, people or all.")
    return share or ("all" if owner is None else "private")


async def create(session: AsyncSession, data: BuildServerIn, user: User | None) -> tuple[BuildServer, str]:
    """An admin's is the installation's, anyone else's their own."""
    owner = await session.get(User, user.id) if user is not None and not user.is_admin else None
    if owner is not None and len(await owned(session, owner.id)) >= MAX_OWN:
        raise ServiceError(f"You have {MAX_OWN} build servers, as many as one person may have. Remove one first.")
    token = _new_token()
    server = BuildServer(
        name=data.name.strip(), token_hash=runner_service._hash(token), owner=owner, share=_share(owner, data.share), limits=data.limits.model_dump(), machine={}, broken={}, forget=[],
        user_ids=await _people(session, owner, data.user_ids), project_ids=await _projects(session, owner, data.project_ids),
    )  # fmt: skip
    session.add(server)
    await session.commit()
    return server, token


async def change(session: AsyncSession, server: BuildServer, data: BuildServerUpdate) -> BuildServer:
    if data.name is not None:
        server.name = data.name.strip()
    if data.limits is not None:
        server.limits = data.limits.model_dump()
    if data.share is not None:
        server.share = _share(server.owner, data.share)
    if data.user_ids is not None:
        server.user_ids = await _people(session, server.owner, data.user_ids, server.user_ids or [])
    if data.project_ids is not None:
        server.project_ids = await _projects(session, server.owner, data.project_ids, server.project_ids or [])
    if data.enabled is not None:
        server.enabled = data.enabled
        if data.enabled:
            server.paused_until, server.paused_reason, server.pauses = None, "", 0
    await settle(session)
    await session.commit()
    return server


async def new_secret(session: AsyncSession, server: BuildServer) -> str:
    token = _new_token()
    server.token_hash = runner_service._hash(token)
    await session.commit()
    return token


async def remove(session: AsyncSession, server: BuildServer) -> None:
    """What waits or runs there goes elsewhere: the queue finds its builds without a server."""
    await _drop(session, server)
    await settle(session)
    await session.commit()


async def _drop(session: AsyncSession, server: BuildServer) -> None:
    """Not committed. No build names it any longer either: another server may get its id."""
    for build in await session.scalars(select(Build).where(Build.status.in_(ACTIVE_BUILDS))):
        if server.id in (build.given or []):
            build.given = [i for i in build.given if i != server.id]
    await session.delete(server)
    await session.flush()


async def settle(session: AsyncSession) -> None:
    """After who may use what changed (sharing, members, owners, people): a person's own server names only projects
    they still work in, and a project keeps no choice of a server that is no longer shared with it. Not committed."""
    servers = {s.id: s for s in await _all(session)}
    for server in servers.values():
        if server.owner is not None and server.project_ids:
            mine = await _works_in(session, server.owner)
            if len(keep := [i for i in server.project_ids if i in mine]) < len(server.project_ids):
                server.project_ids = keep
    for project in await session.scalars(select(Project).where(Project.build_settings.is_not(None))):
        keep = [i for i in chosen(project) if i in servers and foreign(servers[i], project) and offered(servers[i], project)]
        if keep != chosen(project):
            project.build_settings = {**project.build_settings, "chosen_servers": keep}


def owner_changes(project: Project) -> None:
    """What the one before let it build on is not the new owner's choice. Not committed."""
    if chosen(project):
        project.build_settings = {**project.build_settings, "chosen_servers": []}


def compose(url: str, token: str) -> str:
    return (
        "services:\n"
        "  plainboard-builder:\n"
        f"    image: {runner_service.IMAGE}:${{RUNNER_TAG:-{runner_service.tag()}}}\n"
        "    container_name: plainboard-builder\n"
        "    user: root\n"
        "    restart: unless-stopped\n"
        "    command: python -I /usr/local/lib/plainboard/launcher.py uvicorn plainboard_runner.builder.main:app --host 127.0.0.1 --port 8090 --timeout-keep-alive 75\n"
        "    environment:\n"
        f"      PLAINBOARD_URL: {url}\n"
        f"      PLAINBOARD_BUILDER_TOKEN: {token}\n"
        "    volumes:\n"
        "      - /var/run/docker.sock:/var/run/docker.sock\n"
        "      - /var/lib/plainboard-builder:/var/lib/plainboard-builder\n"
    )


async def listing(session: AsyncSession, hub, user: User | None) -> list[BuildServerOut]:
    """An admin (or a read key: ``user`` None) sees all, anyone else their own."""
    servers = [s for s in await _all(session) if user is None or user.is_admin or s.owner_id == user.id]
    if not servers:
        return []
    running = dict((await session.execute(select(Build.server_id, func.count(Build.id)).where(Build.server_id.is_not(None), Build.status.in_(ACTIVE_BUILDS)).group_by(Build.server_id))).all())
    queued = dict((await session.execute(select(Build.project_id, func.count(Build.id)).where(Build.status == BuildStatus.QUEUED).group_by(Build.project_id))).all())
    projects = list(await session.scalars(select(Project).where(Project.id.in_(queued)))) if queued else []
    return [
        _out(s, hub, user, running.get(s.id, 0), sum(queued[p.id] for p in projects if enabled(p) and may_use(s, p) and arch_ok(p, s)))
        for s in servers
    ]


def _out(server: BuildServer, hub, user: User | None, running: int, waiting: int) -> BuildServerOut:
    state, detail = hub.state(server)
    connected = hub.connected(server.id)
    machine = server.machine or {}
    return BuildServerOut(
        id=server.id, name=server.name, owner_id=server.owner_id, owner_name=server.owner.name if server.owner else "", mine=user is not None and server.owner_id == user.id, state=state, state_detail=detail, enabled=server.enabled, connected=connected,
        last_seen_at=utcnow() if connected else server.last_seen_at, version=runner_service.short(server.version), arch=machine.get("arch", ""),
        cpus=machine.get("cpus", 0), memory_mb=machine.get("memory_mb", 0), disk_total_gb=machine.get("disk_total_gb", 0),
        disk_used_gb=machine.get("disk_used_gb", 0), disk_free_gb=machine.get("disk_free_gb", 0), limits=BuilderLimits.model_validate(server.limits or {}),
        share=server.share, user_ids=server.user_ids or [], project_ids=server.project_ids or [], running=running, waiting=waiting,
    )  # fmt: skip


async def out(session: AsyncSession, hub, server_id: int, user: User | None) -> BuildServerOut:
    return next(s for s in await listing(session, hub, user) if s.id == server_id)


async def created(session: AsyncSession, hub, server: BuildServer, token: str, url: str, user: User | None) -> BuildServerCreated:
    return BuildServerCreated(server=await out(session, hub, server.id, user), token=token, compose=compose(url, token))


# --- what goes, goes everywhere ---------------------------------------------------------------


async def project_goes(session: AsyncSession, project_id: int) -> None:
    """A project is deleted: no server names it any longer, and each deletes its folders (when it is there again).
    Not committed."""
    for server in await _all(session):
        server.project_ids = [i for i in server.project_ids or [] if i != project_id]
        server.broken = {k: v for k, v in (server.broken or {}).items() if k != str(project_id)}
        server.forget = [*(i for i in server.forget or [] if i != project_id), project_id]


async def user_goes(session: AsyncSession, user_id: int) -> None:
    """A person is deleted: so are their own servers, no other is shared with them any longer, and what they let
    their projects build on ends. Not committed."""
    for server in await _all(session):
        if server.owner_id == user_id:
            await _drop(session, server)
        elif user_id in (server.user_ids or []):
            server.user_ids = [i for i in server.user_ids if i != user_id]
    for project in await session.scalars(select(Project).where(Project.owner_id == user_id)):
        owner_changes(project)
    await settle(session)


# --- builds ---------------------------------------------------------------------------------


async def list_out(session: AsyncSession, project_id: int, offset: int = 0, limit: int = 50) -> list[BuildOut]:
    """What waits and runs first, then what ended last."""
    q = (
        select(Build, Repository.name, Agent.name, Task.number)
        .join(Repository, Repository.id == Build.repository_id).outerjoin(Agent, Agent.id == Build.agent_id).outerjoin(Task, Task.id == Build.task_id)
        .where(Build.project_id == project_id)
        .order_by(Build.status == BuildStatus.DONE, Build.finished_at.desc(), Build.id.desc()).offset(offset).limit(limit)
    )  # fmt: skip
    return [_build_out(b, repo, agent, number) for b, repo, agent, number in (await session.execute(q)).all()]


def _build_out(b: Build, repository: str, agent: str | None, ticket: int | None) -> BuildOut:
    return BuildOut(
        id=b.id, kind=b.kind, status=b.status, end=b.end, exit_code=b.exit_code, command=b.command, repository=repository, agent=agent, ticket_number=ticket,
        server=b.server_name or None, attempts=b.attempts, reason=b.reason, queued_at=b.created_at, started_at=b.started_at, finished_at=b.finished_at,
    )  # fmt: skip


async def one_out(session: AsyncSession, build: Build) -> BuildOut:
    repo = await session.scalar(select(Repository.name).where(Repository.id == build.repository_id))
    agent = await session.scalar(select(Agent.name).where(Agent.id == build.agent_id)) if build.agent_id else None
    ticket = await session.scalar(select(Task.number).where(Task.id == build.task_id)) if build.task_id else None
    return _build_out(build, repo or "", agent, ticket)


async def get_build(session: AsyncSession, project_id: int, build_id: int) -> Build:
    build = await session.get(Build, build_id)
    if build is None or build.project_id != project_id:
        raise NotFound("Build not found")
    return build


async def by_key(session: AsyncSession, key: str | None) -> Build | None:
    return await session.scalar(select(Build).where(Build.key == key)) if key else None


def no_local(build: Build) -> bool:
    """It never runs on the project's runner (``pb-build --no-local``)."""
    return bool(build.here.get("no_local"))


async def waits(session: AsyncSession, jobs: Iterable[str | None]) -> dict[str, str]:
    """Of these jobs (their ids on the runner) those that only wait for a build's turn, with the reason: check runs that
    are builds, and jobs whose ``pb-build`` waits. ``orchestration/builds.waits`` knows more about it."""
    return {key: b.reason or "Waits for its turn." for key, b in (await queued_of(session, jobs)).items()}


async def queued_of(session: AsyncSession, jobs: Iterable[str | None]) -> dict[str, Build]:
    keys = [k for k in jobs if k]
    if not keys:
        return {}
    owners = {f"job:{k}": k for k in keys}
    q = select(Build).where(Build.status == BuildStatus.QUEUED, or_(Build.key.in_(keys), Build.owner.in_(owners))).order_by(Build.id.desc())
    return {owners.get(b.owner, b.key): b for b in await session.scalars(q)}


async def alive(session: AsyncSession, keys: Iterable[str]) -> set[str]:
    """Which of these jobs are builds that have no result yet."""
    keys = [k for k in keys if k]
    return set(await session.scalars(select(Build.key).where(Build.key.in_(keys), Build.status.in_(ACTIVE_BUILDS)))) if keys else set()


def no_result(build: Build | None) -> bool:
    """It is over and says nothing about the code: cancelled, over its time limit, or no machine could run it."""
    return build is not None and build.status == BuildStatus.DONE and build.end != "exited"


WORD = re.compile(r"[A-Za-z][\w:-]*")
STARTERS = ("env", "time", "nice", "exec", "command", "sudo", "npx", "bunx", "pnpx", "uvx", "corepack")


def family(command: str) -> str:
    """A command without what changes from call to call: program and subcommand (``cargo test``, ``npm run build``,
    ``python -m pytest``). Of a line with several, all of them."""
    found = []
    for part in re.split(r"&&|\|\||[;|\n]", command):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        while words and (re.match(r"\w+=", words[0]) or words[0] in STARTERS or words[0].startswith("-")):
            words = words[1:]
        if not words or words[0] in ("cd", "export", "set", "echo", "source", "."):
            continue
        name = words[0].rpartition("/")[2]
        rest = words[1:]
        if len(rest) > 1 and rest[0] == "-m":
            name = f"{name} -m {rest[1]}"
        elif plain := [w for w in rest if not w.startswith("-") and WORD.fullmatch(w)]:
            name += f" {' '.join(plain[: 2 if plain[0] in ('run', 'exec', 'x') else 1])}"
        if name not in found:
            found.append(name)
    return "; ".join(found)[:200]


def start_memory(largest: int) -> int:
    """For a command that never ran here. ``largest``: what the largest server has for builds."""
    return max(DEFAULT_MEMORY_MB, min(int(largest * START_SHARE), MOST_START_MB))


def more_memory(had: int, peak: int, largest: int) -> int:
    """For a build that ``had`` too little. Few big steps, each is a whole run: the last one is all there is."""
    step = max(had * MEMORY_STEP, start_memory(largest), int(peak * 1.5))
    return largest if step * 2 >= largest else step


def learned_memory(peak: int, fails: dict[str, Any], memory_mb: int) -> int:
    """What a run says the next one needs. The peak is only sampled, so what was too little counts too (``had``)."""
    return max(int(peak * MEMORY_MARGIN), min(int(fails.get("had") or 0) * 2, memory_mb))


# A tool that gave up for want of memory. Not what more memory does not help: metaspace, threads, too large an array.
GAVE_UP = re.compile(
    r"OutOfMemoryError(?!: (?:Metaspace|Compressed class space|Requested array size|unable to create))|Java heap space|GC overhead limit exceeded"
    r"|insufficient memory for the Java Runtime|heap out of memory|cannot allocate memory|memory allocation of \d+ bytes failed|std::bad_alloc"
    r"|virtual memory exhausted|runtime: out of memory|^MemoryError\b",
    re.IGNORECASE | re.MULTILINE,
)
# A child that was killed, by the kernel or by anybody.
KILLED = re.compile(r"\bSIGKILL\b|\bsignal:? 9\b|Killed signal terminated|\b(?:exit (?:code|status):?|Error) 137\b|\bKilled\s*$", re.MULTILINE)


def short_of_memory(output: str, exit_code: int, peak: int, had: int) -> bool:
    """Did a command that failed by itself fail for want of memory? By the end of its output, and only if it used a
    good part of what it had: tools take a share of that for themselves (Java a quarter)."""
    if GAVE_UP.search(output) and (not peak or peak * 8 >= had):
        return True
    return peak * 2 >= had and (exit_code == 137 or bool(KILLED.search(output)))


async def needs(session: AsyncSession, repository_id: int, command: str, largest: int = 0) -> tuple[int, float, int]:
    """Memory (MB), CPUs and disk (MB) this command will need here: from its last runs, else from those of similar
    commands (``family``), else a default. Memory from the highest of the last days: a run in a warm folder needs
    far less than the next one in a cold folder."""
    runs: list[Build] = []
    memory = 0
    for same in (Build.command == command, Build.family == family(command)):
        q = select(Build).where(Build.repository_id == repository_id, same, Build.end == "exited", Build.on_runner.is_(False)).order_by(Build.id.desc()).limit(LAST_RUNS)
        runs = list(await session.scalars(q))
        lately = select(Build.peak_memory_mb, Build.fails, Build.memory_mb, Build.end, Build.on_runner).where(Build.repository_id == repository_id, same, Build.created_at >= utcnow() - MEMORY_DAYS)
        seen = [learned_memory(peak, fails or {}, had) for peak, fails, had, end, on_runner in await session.execute(lately) if (fails or {}).get("had") or end == "exited" and not on_runner]
        memory = max(seen or [learned_memory(b.peak_memory_mb, b.fails or {}, b.memory_mb) for b in runs], default=0)
        if runs or memory:
            break
    memory = max(memory, MIN_MEMORY_MB) if memory else start_memory(largest)
    used = [b.cpu_seconds / took for b in runs if b.cpu_seconds and (took := seconds(b))]
    return memory, max(round(max(used), 1), 0.5) if used else DEFAULT_CPUS, max((b.grew_mb for b in runs), default=0)


def seconds(build: Build) -> int:
    """How long the command ran."""
    return max(int((build.finished_at - build.started_at).total_seconds()), 0) if build.started_at and build.finished_at else 0


async def usage(session: AsyncSession, now: datetime) -> dict[int, float]:
    """Each project's build time lately, in seconds; an hour ago counts half."""
    q = select(Build.project_id, Build.started_at, Build.finished_at).where(Build.started_at.is_not(None), func.coalesce(Build.finished_at, now) >= now - USAGE_WINDOW)
    out: dict[int, float] = {}
    for project_id, started, finished in (await session.execute(q)).all():
        end = finished or now
        out[project_id] = out.get(project_id, 0.0) + max((end - started).total_seconds(), 0) * 0.5 ** (max((now - end).total_seconds(), 0) / HALF_LIFE)
    return out


# --- which build next, and where --------------------------------------------------------------


@dataclass(frozen=True)
class Waiting:
    id: int
    project: int
    kind: str
    waited: float  # seconds
    memory_mb: int
    cpus: float
    place: tuple[int, str]  # repository and slot: its folder on a server, one build at a time
    servers: frozenset[int]  # those it may run on that are ready now
    soon: bool = False  # a server it may use is about to be ready: no reason yet to fall back
    runner: str | None = None  # the project's runner, if it may run there as the last resort
    must: bool = False  # only the runner is left for it, whatever servers there are
    why: str = ""  # said when it waits for lack of a server


@dataclass(frozen=True)
class Running:
    project: int
    server: int
    memory_mb: int
    cpus: float
    place: tuple[int, str]


@dataclass(frozen=True)
class Server:
    id: int
    memory_mb: int
    cpus: float
    warm: dict[int, frozenset[str]] = field(default_factory=dict)  # project -> its slots with a kept folder


@dataclass(frozen=True)
class Choice:
    start: dict[int, int | None]  # build -> server, None: the project's runner
    reasons: dict[int, str]  # the others -> why they wait
    places: dict[int, tuple[int, int]] = field(default_factory=dict)  # of those that wait for a runner's turn: about the how manieth of how many


NO_SERVER = "Waits for a build server: none that this project may use is ready."
NOT_SHARED = "Waits for a build server: none is shared with this project."
BROKEN = "Waits: the project's image or setup script fails on the build servers until one of them changes."
SOON = "Waits for a build server that is just connecting."
LARGER = "Waits for a build server with more memory: what the ready ones have was not enough."
FULL = "Waits for free memory on a build server."
BUSY = "Waits for free CPU on a build server: other builds of this project are running."
SAME_PLACE = "Waits for another build that uses the same folder."
RUNNER_TURN = "Waits for a free place on the project's runner."
RUNNER_FULL = "Waits for a free place on the project's runner, because no build server is ready."
NOT_READY = "No build server that this project may use is ready."
ENDS = {  # the same for a build that does not wait then (``no_local``)
    NOT_SHARED: "No build server is shared with this project.",
    BROKEN: "The project's image or setup script fails on the build servers.",
    LARGER: "No other build server is ready that has more memory: what it had was not enough.",
}


def _places(waiting: list[Waiting], spent: dict[int, float]) -> dict[int, tuple[int, int]]:
    """Who waits for a runner's turn, in the order they would get it if nothing changed: projects take turns here too."""
    out: dict[int, tuple[int, int]] = {}
    for runner in {w.runner for w in waiting}:
        turns = dict(spent)
        left: dict[int, list[Waiting]] = {}
        for w in waiting:
            if w.runner == runner:
                left.setdefault(w.project, []).append(w)
        many = sum(map(len, left.values()))
        for n in range(many):
            project = min(left, key=lambda p: (turns.get(p, 0.0), -max(w.waited for w in left[p]), p))
            out[left[project].pop(0).id] = (n + 1, many)
            turns[project] = turns.get(project, 0.0) + PLACED
            if not left[project]:
                del left[project]
    return out


def choose(waiting: list[Waiting], servers: list[Server], running: list[Running], usage: dict[int, float], runner_free: dict[str, int]) -> Choice:
    """Which builds start now, and where.

    - Next is the project with the least build time lately, so fifty builds of one project don't hold up another.
      Within a project the more urgent kind, and among these the one that waits longest (``RANK_STEP``).
    - The first build of a project on a server starts as soon as its memory is free; CPU is then shared. A further
      one only while CPU is free too: alone, a project may fill the whole server.
    - Of several servers the one with its warm folder, unless that one is much busier.
    - A build that waits long for more memory than is free (``HOLD_AFTER``) keeps others from taking it away.
    - The project's runner only when no server it may use is ready, and only its free places (``runner_free``)."""
    machines = {s.id: s for s in servers}
    memory = {s.id: s.memory_mb for s in servers}
    load = {s.id: 0.0 for s in servers}
    places: set[tuple[int, int, str]] = set()
    here: dict[tuple[int, int], int] = {}  # (server, project) -> builds
    for r in running:
        if r.server in machines:
            memory[r.server] -= r.memory_mb
            load[r.server] += r.cpus
            places.add((r.server, *r.place))
            here[r.server, r.project] = here.get((r.server, r.project), 0) + 1
    spent = dict(usage)
    free = dict(runner_free)
    held: set[int] = set()  # servers whose room a big build waits for
    start: dict[int, int | None] = {}
    reasons: dict[int, str] = {}
    line: list[Waiting] = []  # for a place on a runner
    left: dict[int, list[Waiting]] = {}
    for w in sorted(waiting, key=lambda w: (RANK.get(w.kind, 2) - w.waited / RANK_STEP, w.id)):
        left.setdefault(w.project, []).append(w)

    def need(w: Waiting, server: int) -> int:
        return min(w.memory_mb, machines[server].memory_mb)  # more than the machine has: all of it

    def slower(w: Waiting, server: int) -> float:
        slots = machines[server].warm.get(w.project)
        cold = 2.0 if slots is None else 1.0 if w.place[1] in slots else 1.4
        return cold * max(1.0, (load[server] + w.cpus) / max(machines[server].cpus, 0.1))

    while left:
        project = min(left, key=lambda p: (spent.get(p, 0.0), -max(w.waited for w in left[p]), p))
        w = left[project].pop(0)
        if not left[project]:
            del left[project]
        usable = [i for i in sorted(w.servers) if i in machines and not w.must]
        if not usable:
            if w.runner is None:
                reasons[w.id] = w.why or NO_SERVER
            elif w.soon and not w.must:
                reasons[w.id] = SOON
            elif free.get(w.runner, 0) > 0:
                free[w.runner] -= 1
                start[w.id] = None
                spent[project] = spent.get(project, 0.0) + PLACED
            else:
                reasons[w.id] = RUNNER_TURN if w.must else RUNNER_FULL
                line.append(w)
            continue
        open_places = [i for i in usable if (i, *w.place) not in places]
        fits = [i for i in open_places if i not in held and need(w, i) <= memory[i]]
        now = [i for i in fits if not here.get((i, project)) or load[i] + w.cpus <= machines[i].cpus]
        if now:
            server = min(now, key=lambda i: (slower(w, i), -memory[i], i))
            start[w.id] = server
            memory[server] -= need(w, server)
            load[server] += w.cpus
            places.add((server, *w.place))
            here[server, project] = here.get((server, project), 0) + 1
            spent[project] = spent.get(project, 0.0) + PLACED
            continue
        reasons[w.id] = SAME_PLACE if not open_places else BUSY if fits else FULL
        if open_places and not fits and w.waited >= HOLD_AFTER:
            held.add(max(open_places, key=lambda i: (memory[i], i)))
    return Choice(start, reasons, _places(line, spent))
