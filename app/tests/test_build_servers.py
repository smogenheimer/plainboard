"""Build servers (#299): rights, the fair queue, what happens when a server goes, and check runs on them."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta

import httpx
import pytest
from conftest import idle, runs_of, wait_for
from plainboard_protocol import JobState
from plainboard_protocol.builds import BuilderStatus, BuildHeads, BuildHeadsSpec, BuildState
from plainboard_protocol.tunnel import DATA, pack
from sqlalchemy import select, update
from starlette.websockets import WebSocketDisconnect
from test_flow import assignments, chat, handed, job_tick, land_tick, make_member, team_with_branches, tool_results
from test_users import as_admin, new_user, sign_in

from plainboard.db import sessionmaker
from plainboard.events import bus, personal
from plainboard.models import Agent, Build, BuildServer, InboxItem, utcnow
from plainboard.orchestration import builds as queue
from plainboard.orchestration.build_servers import BuilderClient
from plainboard.orchestration.builds import Builds
from plainboard.orchestration.runner_client import RunnerError, RunnerUnavailable
from plainboard.orchestration.tunnel import Tunnel, TunnelClosed
from plainboard.services import board as board_service
from plainboard.services import builds as build_service
from plainboard.services.builds import Running, Server, Waiting, choose


def _add(client, **more) -> dict:
    resp = client.post("/api/build-servers", json={"name": "Big box", **more})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_servers_and_the_projects_switch(client, project):
    pid = project["id"]
    made = _add(client, limits={"memory_mb": 16000, "disk_free_gb": 50})
    assert made["token"].startswith("pbb_") and made["token"] in made["compose"]
    shown = client.get("/api/build-servers").json()
    assert [(s["name"], s["state"], s["limits"]["memory_mb"]) for s in shown] == [("Big box", "away", 16000)] and "token" not in shown[0]
    settings = client.get(f"/api/projects/{pid}/builds/settings").json()
    assert (settings["enabled"], settings["fallback"], [s["name"] for s in settings["servers"]]) == (False, "runner", ["Big box"])
    saved = client.put(f"/api/projects/{pid}/builds/settings", json={"enabled": True, "fallback": "wait"}).json()
    assert saved["enabled"] and saved["servers_reason"]
    assert client.put(f"/api/projects/{pid}/builds/settings", json={"secrets": ["NOPE"]}).status_code == 400
    sid = shown[0]["id"]
    client.patch(f"/api/build-servers/{sid}", json={"share": "projects", "project_ids": []})
    assert client.get(f"/api/projects/{pid}/builds/settings").json()["servers"] == []
    client.patch(f"/api/build-servers/{sid}", json={"project_ids": [pid]})
    assert client.delete(f"/api/projects/{pid}").status_code == 204
    assert client.get("/api/build-servers").json()[0]["project_ids"] == []
    assert client.delete(f"/api/build-servers/{sid}").status_code == 204


# --- which build next, and where ---------------------------------------------------------------


def wait(id: int, project: int, servers=(1,), kind: str = "check", waited: float = 0, memory: int = 4000, cpus: float = 2, slot: str = "checks", **more) -> Waiting:
    more.setdefault("runner", "built-in")
    return Waiting(id=id, project=project, kind=kind, waited=waited, memory_mb=memory, cpus=cpus, place=(project * 1000 + id, slot), servers=frozenset(servers), **more)


BOX = Server(1, 32000, 8)


def test_fifty_builds_of_one_project_do_not_hold_up_another():
    many = [wait(i, 1, waited=1000 - i) for i in range(50)]
    first = choose(many, [BOX], [], {}, {})
    assert len(first.start) == 4  # alone it may use the whole server: until its CPUs are taken
    running = [Running(1, 1, 4000, 2, (1000 + i, "checks")) for i in first.start]
    left = [w for w in many if w.id not in first.start]
    # Another project comes last and starts at once: memory is free, the CPUs are shared then.
    then = choose([*left, wait(99, 2)], [BOX], running, {1: 300.0}, {})
    assert list(then.start) == [99] and then.reasons[left[0].id] == build_service.BUSY
    # One place gets free: it goes to who built less lately, however long the others wait.
    full = [Running(3, 1, 28000, 7, (1, "checks"))]
    assert list(choose([*left, wait(99, 2)], [BOX], full, {1: 300.0, 2: 10.0}, {}).start) == [99]


def test_many_projects_take_turns_and_nobody_starves():
    usage: dict[int, float] = {}
    queue = [wait(p * 100 + i, p, memory=8000) for p in range(1, 21) for i in range(10)]
    started: list[int] = []
    while queue:
        out = choose(queue, [BOX], [], usage, {})
        assert out.start
        for w in [w for w in queue if w.id in out.start]:
            usage[w.project] = usage.get(w.project, 0) + 300
            started.append(w.project)
            queue.remove(w)
        if len(started) <= 20:
            assert len(set(started)) == len(started)  # nobody has a second turn before everybody had the first
    assert all(started.count(p) == 10 for p in range(1, 21))


def test_within_a_project_the_repair_goes_first_and_waiting_raises_the_rank():
    room = [Server(1, 4000, 8)]
    assert list(choose([wait(1, 1, kind="agent"), wait(2, 1), wait(3, 1, kind="repair")], room, [], {}, {}).start) == [3]
    assert list(choose([wait(1, 1, kind="agent", waited=1300), wait(2, 1, waited=10)], room, [], {}, {}).start) == [1]


def test_the_warm_server_is_preferred_unless_it_is_much_busier():
    warm, cold = Server(1, 32000, 8, {1: frozenset({"checks"})}), Server(2, 64000, 8)
    assert choose([wait(1, 1, (1, 2))], [warm, cold], [], {}, {}).start == {1: 1}
    busy = [Running(9, 1, 8000, 16, (i, "x")) for i in range(2)]
    assert choose([wait(1, 1, (1, 2))], [warm, cold], busy, {}, {}).start == {1: 2}
    same = [Running(1, 1, 100, 0, (1001, "checks"))]
    assert choose([wait(1, 1)], [warm], same, {}, {}).reasons == {1: build_service.SAME_PLACE}


def test_a_big_build_gets_its_room_in_the_end():
    running = [Running(3, 1, 12000, 2, (1, "x"))]
    big, small = wait(1, 1, memory=30000, waited=60), wait(2, 2, memory=4000)
    assert choose([big, small], [BOX], running, {2: 50.0}, {}).start == {2: 1}  # it goes past
    old = wait(1, 1, memory=30000, waited=700)
    out = choose([old, small], [BOX], running, {2: 50.0}, {})
    assert out.start == {} and out.reasons[1] == build_service.FULL
    assert choose([wait(1, 1, memory=90000)], [BOX], [], {}, {}).start == {1: 1}  # more than there is: the whole server


def test_the_runner_is_the_last_resort_with_few_places():
    none = [wait(i, i, ()) for i in range(1, 5)]
    out = choose(none, [], [], {}, {"built-in": 2})
    assert list(out.start.values()) == [None, None] and set(out.reasons.values()) == {build_service.RUNNER_FULL}
    assert choose([wait(1, 1, (), runner=None)], [], [], {}, {"built-in": 2}).reasons == {1: build_service.NO_SERVER}
    assert choose([wait(1, 1, (), soon=True)], [], [], {}, {"built-in": 2}).reasons == {1: build_service.SOON}
    full = [Running(9, 1, 32000, 8, (1, "x"))]
    assert choose([wait(1, 1)], [BOX], full, {}, {"built-in": 2}).start == {}  # a server that is only full is waited for
    assert choose([wait(1, 1, must=True)], [BOX], [], {}, {"built-in": 2}).start == {1: None}


def test_places_on_the_runner_take_turns_between_projects():
    many = [wait(i, 1, (), waited=100 - i) for i in range(4)]
    out = choose([*many, wait(9, 2, ())], [], [], {2: 30.0}, {"built-in": 1})
    assert out.start == {0: None} and out.places == {9: (1, 4), 1: (2, 4), 2: (3, 4), 3: (4, 4)}


# --- in the app ---------------------------------------------------------------------------------


class FakeBuilder:
    """Stands in for the builder on a build server: what it is asked, and the builds it knows."""

    def __init__(self) -> None:
        self.builds: dict[str, BuildState] = {}
        self.out: dict[str, bytes] = {}
        self.specs: list = []
        self.packs: list[tuple[str, bytes]] = []
        self.gone_projects: list[int] = []
        self.dropped: list[str] = []
        self.down = False
        self.archive = b"the archive of the result files"
        self.machine = BuilderStatus(ready=True, arch="x86_64", cpus=8, memory_mb=32000, disk_total_gb=500, disk_free_gb=300)

    def _up(self) -> None:
        if self.down:
            raise RunnerUnavailable("not connected")

    async def set_limits(self, limits) -> None:
        self._up()
        self.limits = limits

    async def status(self):
        self._up()
        return self.machine

    async def heads(self, spec):
        self._up()
        return BuildHeads()

    async def put_source(self, key, project, repository, commit, pack, submodule="") -> None:
        self._up()
        self.packs.append((commit, b"".join([c async for c in pack])))

    async def start(self, spec):
        self._up()
        self.specs.append(spec)
        self.builds[spec.id] = BuildState(phase="running", started_at=1000.0)
        self.out[spec.id] = b""
        return self.builds[spec.id]

    async def known(self):
        self._up()
        return dict(self.builds)

    async def output(self, key, offset, limit=1 << 20) -> bytes:
        self._up()
        return self.out[key][offset : offset + limit]

    async def results(self, key, offset, limit) -> bytes:
        self._up()
        return self.archive[offset : offset + min(limit, 5)]

    async def forget(self, key) -> None:
        self._up()
        self.dropped.append(key)
        self.builds.pop(key, None)

    async def forget_project(self, project_id) -> None:
        self._up()
        self.gone_projects.append(project_id)

    def says(self, key: str, text: str) -> None:
        self.out[key] += text.encode()
        self.builds[key] = self.builds[key].model_copy(update={"output_bytes": len(self.out[key])})

    def ends(self, key: str, end: str = "exited", code: int | None = 0, seconds: float = 90) -> None:
        self.builds[key] = self.builds[key].model_copy(update={"phase": "ended", "end": end, "exit_code": code, "finished_at": 1000.0 + seconds, "peak_memory_mb": 6000, "cpu_seconds": 180, "disk_mb": 700})


class Farm:
    """Build servers with fake builders, and the queue looked at by hand."""

    def __init__(self, client, monkeypatch) -> None:
        self.client, self.boxes, self.tunnels = client, {}, {}
        self.builds = client.app_ref.state.runs.builds
        self.runner = client.app_ref.state.runner
        client.portal.call(self._no_loops)
        self.builds.servers.make_client = lambda server_id: self.boxes[server_id]
        monkeypatch.setattr(queue, "GRACE_SECONDS", 0)
        assemble = self.runner.assemble_train

        async def with_commits(spec):
            result = await assemble(spec)
            result.head_sha = f"{len(self.runner.train_specs):040x}"
            return result

        monkeypatch.setattr(self.runner, "assemble_train", with_commits)

    async def _no_loops(self) -> None:
        for task in (self.builds._task, self.client.app_ref.state.landing._task):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def add(self, name: str = "Big box", **more) -> tuple[int, FakeBuilder]:
        server_id = self.client.post("/api/build-servers", json={"name": name, **more}).json()["server"]["id"]
        self.boxes[server_id] = FakeBuilder()
        self.connect(server_id)
        return server_id, self.boxes[server_id]

    def connect(self, server_id: int) -> None:
        async def nothing(_frame) -> None:
            pass

        self.boxes[server_id].down = False
        self.tunnels[server_id] = Tunnel(nothing, server_id)
        self.client.portal.call(self.builds.connected, server_id, self.tunnels[server_id], {"version": "", "role": "builder", "features": ["flow", "agent_builds"]})

    def leave(self, server_id: int, seconds: float = 0) -> None:
        self.boxes[server_id].down = True
        self.client.portal.call(self.builds.gone, server_id, self.tunnels[server_id])
        self.builds.servers.away_since[server_id] = time.monotonic() - seconds

    def look(self, times: int = 1) -> None:
        async def once() -> None:
            self.builds._later.clear()
            self.builds._asked.clear()
            self.builds.watch.looked = -1e9
            await self.builds.tick(wait=True)
            await asyncio.gather(*self.builds._giving.values())

        for _ in range(times):
            self.client.portal.call(once)

    def switch(self, pid: int, **more) -> None:
        resp = self.client.put(f"/api/projects/{pid}/builds/settings", json={"enabled": True, **more})
        assert resp.status_code == 200, resp.text

    def listed(self, pid: int) -> list[dict]:
        return self.client.get(f"/api/projects/{pid}/builds").json()

    def set(self, table, values: dict, *where) -> None:
        async def change() -> None:
            async with sessionmaker()() as s:
                await s.execute(update(table).where(*where).values(**values))
                await s.commit()

        self.client.portal.call(change)

    def restart(self) -> None:
        """What a restart of the app leaves: the rows."""

        async def again() -> None:
            old = self.builds
            new = self.client.app_ref.state.runs.builds = Builds(self.client.app_ref.state.runs)
            new.servers.make_client = old.servers.make_client
            await new.start()
            new._task.cancel()
            await asyncio.gather(new._task, return_exceptions=True)
            self.builds = new

        self.client.portal.call(again)


@pytest.fixture
def farm(client, monkeypatch) -> Farm:
    return Farm(client, monkeypatch)


def check_waits(client, farm: Farm, pid: int, **settings) -> dict:
    """A train whose check command is in the queue."""
    farm.switch(pid, **settings)
    team_with_branches(client, pid, ["feat-a"])
    land_tick(client)
    (build,) = farm.listed(pid)
    assert build["status"] == "queued" and not farm.runner.check_specs
    return build


def key_of(farm: Farm) -> str:
    return next(iter(farm.runner.mirrors))


def landed(farm: Farm) -> bool:
    return len(farm.runner.land_specs) == 1


def test_a_check_run_goes_to_a_build_server_and_lands_what_passed(client, project, farm):
    pid = project["id"]
    client.post(f"/api/projects/{pid}/secrets", json={"name": "NPM_KEY", "value": "very-secret-value"})
    client.post(f"/api/projects/{pid}/secrets", json={"name": "OTHER", "value": "not-for-builds"})
    _, box = farm.add(limits={"memory_mb": 16000})
    check_waits(client, farm, pid, secrets=["NPM_KEY"], image="node:24")
    farm.look()
    (spec,) = box.specs
    assert (spec.command, spec.slot, spec.cwd, spec.env, spec.environment.image) == ("./ci.sh", "checks", "api", {"NPM_KEY": "very-secret-value"}, "node:24")
    commit = spec.sources[0].commit
    assert box.packs == [(commit, b"PACK" + commit.encode())] and farm.runner.packs[0].train and box.limits.memory_mb == 16000
    box.says(spec.id, "compiling with very-secret-value\nhalf a li")
    farm.look()
    assert farm.runner.mirrors[spec.id] == b"compiling with [secret NPM_KEY]\n"  # whole lines, without secrets
    (build,) = farm.listed(pid)
    assert (build["status"], build["server"], build["kind"], build["attempts"]) == ("running", "Big box", "check", 1)
    assert client.get("/api/build-servers").json()[0]["running"] == 1
    land_tick(client)
    assert not landed(farm)
    box.says(spec.id, "ne\n")
    box.ends(spec.id, seconds=90)
    farm.look()
    assert farm.runner.mirrors[spec.id].endswith(b"half a line\n") and spec.id in box.dropped
    land_tick(client)
    assert landed(farm) and farm.listed(pid)[0]["end"] == "exited"
    (train,) = client.get(f"/api/projects/{pid}/work-report?days=1").json()["trains"]
    assert train["check_seconds"] == 90  # the command's time, not the queue's
    # What it needed is what the next one asks for.
    assert client.portal.call(_needs, "./ci.sh") == (7200, 2.0, 700)


async def _needs(command: str):
    async with sessionmaker()() as s:
        return await build_service.needs(s, await s.scalar(select(Build.repository_id)), command)


def test_a_failed_command_is_a_failed_check(client, project, farm):
    pid = project["id"]
    _, box = farm.add()
    check_waits(client, farm, pid)
    farm.look()
    box.says(key_of(farm), "error: it does not compile\n")
    box.ends(key_of(farm), code=2)
    farm.look()
    land_tick(client)
    assert not landed(farm)
    wait_for(lambda: idle(client, pid))
    (repair,) = [a for a in assignments(client, pid) if a["title"].startswith("Repair branch")]
    assert "exit code 2" in repair["instructions"] and "it does not compile" in repair["instructions"]


@pytest.mark.parametrize("end", ["lost", "disk", "memory", "environment"])
def test_what_a_machine_did_never_fails_a_check(client, project, farm, end):
    pid = project["id"]
    first, box = farm.add()
    check_waits(client, farm, pid)
    farm.look()
    key = key_of(farm)
    box.says(key, "half of the output\n")
    farm.look()
    second, other = farm.add("Other box")
    if end == "lost":
        farm.leave(first, queue.AWAY_SECONDS + 1)
    else:
        box.ends(key, end, None)
    farm.look(2)
    land_tick(client)
    assert not landed(farm) and not [a for a in assignments(client, pid) if "epair" in a["title"]]
    (build,) = farm.listed(pid)
    assert (build["status"], build["attempts"], build["exit_code"]) == ("running", 2, None) and build["reason"].startswith("Runs again")
    where = box if end == "memory" and not other.specs else other  # more memory may be on the same server
    assert where.specs[-1].id == key and farm.runner.mirrors[key] == b""  # its log starts anew
    if end == "memory":
        assert where.specs[-1].memory_mb > box.specs[0].memory_mb
    if end == "disk":
        assert (box.specs[0].disk_mb, where.specs[-1].disk_mb) == (0, 700)
    where.ends(key)
    farm.look()
    land_tick(client)
    assert landed(farm)
    told = [t for t in inbox(client, pid) if "could not be prepared" in t]
    assert len(told) == (end == "environment") and not any("box" in t or "offline" in t for t in inbox(client, pid))


def big(farm: Farm, server_id: int, memory_mb: int) -> None:
    farm.boxes[server_id].machine = farm.boxes[server_id].machine.model_copy(update={"memory_mb": memory_mb, "cpus": 32})
    farm.set(BuildServer, {"machine": farm.boxes[server_id].machine.model_dump(mode="json")}, BuildServer.id == server_id)
    farm.look()


def runs_with(farm: Farm, box: FakeBuilder, key: str, needs: int) -> list[int]:
    """The memory it got each time, until ``needs`` was there or the project's runner has it."""
    while key in box.builds and box.specs[-1].memory_mb < needs:
        box.builds[key] = box.builds[key].model_copy(update={"phase": "ended", "end": "memory", "peak_memory_mb": box.specs[-1].memory_mb * 3 // 4})
        farm.look(2)
    return [x.memory_mb for x in box.specs]


def test_a_build_gets_all_a_server_has_before_the_runner(client, project, farm):
    pid = project["id"]
    server_id, box = farm.add()
    big(farm, server_id, 122_000)
    check_waits(client, farm, pid)
    farm.set(Build, {"memory_mb": 4096})  # as learned from quick runs; it needs 12 GB
    farm.look()
    key = key_of(farm)
    assert runs_with(farm, box, key, 12_288) == [4096, 28_975] and not farm.runner.check_specs
    box.ends(key)
    farm.look()
    (build,) = farm.listed(pid)
    assert (build["end"], build["server"], build["attempts"]) == ("exited", "Big box", 2)
    assert client.portal.call(_needs, "./ci.sh")[0] == 8192  # twice what was not enough, although the peak seen was lower


@pytest.mark.parametrize("fallback", ["runner", "wait"])
def test_only_what_no_server_has_memory_for_goes_to_the_runner(client, project, farm, fallback):
    pid = project["id"]
    small_id, small = farm.add("Small box")
    server_id, box = farm.add()
    big(farm, small_id, 8000)
    big(farm, server_id, 122_000)
    check_waits(client, farm, pid, fallback=fallback)
    farm.set(Build, {"memory_mb": 4096})
    farm.leave(server_id, 3600)
    farm.look()
    key = key_of(farm)
    farm.connect(server_id)
    farm.look()
    small.ends(key, "memory", None)
    farm.look(2)
    assert runs_with(farm, box, key, 10**6) == [28_975, 115_900] and len(small.specs) == 1
    (build,) = farm.listed(pid)
    assert (len(farm.runner.check_specs), build["reason"]) == ((1, queue.AGAIN["memory"]) if fallback == "runner" else (0, queue.NO_MEMORY))


def test_a_tool_that_gives_up_for_want_of_memory_runs_again_until_it_had_all(client, project, farm):
    pid = project["id"]
    server_id, box = farm.add()
    big(farm, server_id, 122_000)
    check_waits(client, farm, pid)
    farm.look()
    key = key_of(farm)

    def fails() -> dict:
        box.says(key, "> java.lang.OutOfMemoryError: Java heap space\nBUILD FAILED\n")
        box.ends(key, code=1)
        box.builds[key] = box.builds[key].model_copy(update={"peak_memory_mb": box.specs[-1].memory_mb // 4})
        farm.look(2)
        return farm.listed(pid)[0]

    assert (fails()["status"], [x.memory_mb for x in box.specs]) == ("running", [28_975, 115_900])
    build = fails()
    assert (build["status"], build["end"], build["exit_code"], build["server"]) == ("done", "exited", 1, "Big box")
    assert client.portal.call(_needs, "./ci.sh")[0] == 34_770  # its peak, not the whole server


def test_what_tells_a_want_of_memory_from_a_failing_test():
    short = build_service.short_of_memory
    assert short("OpenJDK: java.lang.OutOfMemoryError: Java heap space", 1, 1100, 4096) and short("fork: Cannot allocate memory", 2, 0, 4096)
    rustc = "error: could not compile `api`\n  process didn't exit successfully: `rustc` (signal: 9, SIGKILL: kill)\n"
    assert short(rustc, 101, 3500, 4096) and short("", 137, 3900, 4096)
    assert not short(rustc, 101, 300, 4096)  # somebody else killed it
    assert not short("java.lang.OutOfMemoryError: Java heap space", 1, 2000, 28_000)  # a heap of its own fixed size
    assert not short("java.lang.OutOfMemoryError: Metaspace", 1, 3000, 4096) and not short("FAILED test_a.py - assert 1 == 2", 1, 4000, 4096)


def test_the_need_is_the_highest_of_the_last_days(client, project, farm):
    pid = project["id"]
    farm.add()
    check_waits(client, farm, pid)

    async def ran(peaks: list[int], days: float, **more) -> None:
        async with sessionmaker()() as s:
            b = await s.scalar(select(Build).order_by(Build.id).limit(1))
            for peak in peaks:
                values = {"end": "exited", "status": "done", "peak_memory_mb": peak, "memory_mb": 29_000, "fails": {}, **more}
                s.add(Build(key=f"{time.monotonic_ns():032x}", project_id=pid, repository_id=b.repository_id, kind="check", slot="checks", command="./ci.sh", created_at=utcnow() - timedelta(days=days), **values))
            await s.commit()

    client.portal.call(ran, [90_000], 5)  # too long ago
    client.portal.call(ran, [10_000], 2)
    client.portal.call(ran, [2000] * 8, 1)  # warm
    assert client.portal.call(_needs, "./ci.sh")[0] == 12_000
    farm.set(Build, {"created_at": utcnow() - timedelta(days=5)}, Build.peak_memory_mb == 10_000)
    assert client.portal.call(_needs, "./ci.sh")[0] == 2400

    async def ended_on_the_runner() -> None:
        await ran([9000], 1, on_runner=True, fails={"memory": 1, "had": 15_000})

    client.portal.call(ended_on_the_runner)
    assert client.portal.call(_needs, "./ci.sh")[0] == 29_000
    assert [build_service.start_memory(x) for x in (0, 8000, 32_000, 122_000, 500_000)] == [4096, 4096, 8000, 30_500, 32_768]


def test_refs_and_submodules_go_along_and_what_no_server_can_have_runs_on_the_runner(client, project, farm):
    pid = project["id"]
    _, box = farm.add()
    tag, inner, inner_tag = "7" * 40, "8" * 40, "9" * 40
    farm.runner.build_code = {
        "branch": "train/x", "refs": {"refs/tags/v1": tag, "refs/remotes/origin/HEAD": "ref: refs/remotes/origin/main"},
        "submodules": [{"path": "libs/one", "commit": inner, "refs": {"refs/tags/v2": inner_tag}}],
    }  # fmt: skip
    check_waits(client, farm, pid)
    farm.look()
    (source,) = box.specs[-1].sources
    assert (source.branch, source.refs["refs/tags/v1"], source.submodules[0].path) == ("train/x", tag, "libs/one")
    assert [(p.submodule, p.commit, p.more) for p in farm.runner.packs] == [(None, source.commit, [source.commit, tag]), ("libs/one", inner, [inner, inner_tag])]
    key = box.specs[-1].id
    box.ends(key, "access", None)  # git asked for a sign-in: no result of the code, and no server is asked again
    farm.look(2)
    (build,) = farm.listed(pid)
    assert (build["status"], build["server"]) == ("running", None) and "sign-in" in build["reason"]
    assert farm.runner.check_specs[-1].id == key and len(box.specs) == 1


def test_code_no_server_can_have_is_never_sent(client, project, farm):
    _, box = farm.add()
    farm.runner.build_code = {"problem": "its files go through the git filter “lfs” (Git LFS)"}
    check_waits(client, farm, project["id"])
    farm.look(2)
    (build,) = farm.listed(project["id"])
    assert (build["status"], build["server"]) == ("running", None) and not box.packs and not box.specs


def inbox(client, pid: int) -> list[str]:
    async def texts() -> list[str]:
        async with sessionmaker()() as s:
            return list(await s.scalars(select(InboxItem.text).join(Agent, Agent.id == InboxItem.agent_id).where(Agent.project_id == pid)))

    return client.portal.call(texts) + [r["input_text"] or "" for r in runs_of(client, pid)]


def test_a_short_break_of_the_line_costs_nothing(client, project, farm):
    pid = project["id"]
    first, box = farm.add()
    check_waits(client, farm, pid)
    farm.look()
    key = key_of(farm)
    farm.leave(first, 60)
    box.says(key, "written meanwhile\n")
    farm.look()
    assert farm.listed(pid)[0]["server"] == "Big box"
    box.ends(key)
    farm.connect(first)
    farm.look()
    land_tick(client)
    assert landed(farm) and len(box.specs) == 1 and farm.runner.mirrors[key] == b"written meanwhile\n"


def test_a_server_that_hangs_holds_up_no_other(client, project, farm):
    """One is connected but answers nothing any more: what the other one built still lands."""
    pid = project["id"]
    _, box = farm.add()
    check_waits(client, farm, pid)
    farm.look()
    _, stuck = farm.add("Stuck box")
    box.ends(key_of(farm))

    async def looks() -> None:
        answers = asyncio.Event()
        stuck.status = stuck.known = answers.wait
        for _ in range(40):
            await asyncio.wait_for(farm.builds.tick(), 5)
            await asyncio.sleep(0.05)
        for task in farm.builds._tasks.values():
            task.cancel()

    client.portal.call(looks)
    assert farm.listed(pid)[0]["end"] == "exited"
    land_tick(client)
    assert landed(farm)


def test_a_server_that_comes_back_late_stops_what_another_one_has_and_a_result_counts_once(client, project, farm):
    pid = project["id"]
    first, box = farm.add()
    check_waits(client, farm, pid)
    farm.look()
    key = key_of(farm)
    _, other = farm.add("Other box")
    farm.leave(first, queue.AWAY_SECONDS + 1)
    farm.look(2)
    assert [s.id for s in other.specs] == [key]
    farm.connect(first)  # still building it: told to stop, the other one goes on
    farm.look()
    assert box.dropped == [key] and farm.listed(pid)[0]["server"] == "Other box"
    other.ends(key)
    farm.look()
    box.builds[key] = BuildState(phase="ended", end="exited", exit_code=1)  # and a second result, much too late
    farm.look()
    land_tick(client)
    assert landed(farm) and [(b["end"], b["exit_code"]) for b in farm.listed(pid)] == [("exited", 0)]
    assert box.dropped == [key, key]


def test_the_result_of_a_server_that_was_taken_for_lost_counts_if_it_is_the_first(client, project, farm):
    pid = project["id"]
    first, box = farm.add()
    check_waits(client, farm, pid)
    farm.look()
    key = key_of(farm)
    _, other = farm.add("Other box")
    farm.leave(first, queue.AWAY_SECONDS + 1)
    farm.look(2)
    box.says(key, "all of it\n")
    box.ends(key)
    farm.connect(first)
    farm.look()
    land_tick(client)
    assert landed(farm) and key in other.dropped and farm.runner.mirrors[key] == b"all of it\n"


def test_lost_twice_goes_to_the_projects_runner(client, project, farm):
    pid = project["id"]
    first, _ = farm.add()
    second, _ = farm.add("Other box")
    farm.add("Third box")
    check_waits(client, farm, pid)
    farm.look()
    for _ in range(2):
        farm.leave(next(s["id"] for s in client.get("/api/build-servers").json() if s["running"]), queue.AWAY_SECONDS + 1)
        farm.look(2)
    (build,) = farm.listed(pid)
    assert (build["status"], build["server"], build["attempts"]) == ("running", None, 3)
    (spec,) = farm.runner.check_specs
    farm.runner.jobs[spec.id] = JobState(running=False, exit_code=0, log_path="/jobs/x.log")
    farm.look()
    land_tick(client)
    assert landed(farm)


def test_an_app_restart_during_a_build_loses_nothing(client, project, farm):
    pid = project["id"]
    first, box = farm.add()
    check_waits(client, farm, pid)
    farm.look()
    key = key_of(farm)
    box.says(key, "before\n")
    farm.look()
    farm.restart()
    farm.runner.jobs.clear()  # the runner was updated with it: it no longer knows the job that shows the build
    land_tick(client)
    assert farm.listed(pid)[0]["status"] == "running" and not landed(farm)  # not taken for lost
    box.says(key, "after\n")
    box.ends(key)
    farm.connect(first)
    farm.look(3)
    assert farm.runner.mirrors[key] == b"before\nafter\n" and len(box.specs) == 1
    land_tick(client)
    assert landed(farm)


def test_without_a_server_the_runner_takes_few_and_a_project_can_wait_instead(client, project, farm):
    pid = project["id"]
    client.put("/api/settings", json={"values": {"builds_on_runner": 0}})
    check_waits(client, farm, pid)
    farm.look()
    assert farm.listed(pid)[0]["reason"] == build_service.RUNNER_FULL
    farm.switch(pid, fallback="wait")
    client.put("/api/settings", json={"values": {"builds_on_runner": 2}})
    farm.look()
    assert farm.listed(pid)[0]["reason"] == "Waits for a build server: none is shared with this project." and not farm.runner.check_specs
    farm.switch(pid, fallback="runner")
    farm.look()
    (spec,) = farm.runner.check_specs
    assert spec.id == key_of(farm) and farm.listed(pid)[0]["status"] == "running"
    farm.runner.jobs[spec.id] = JobState(running=False, exit_code=1, log_path="/jobs/x.log", tail="broken")
    farm.look()
    land_tick(client)
    assert farm.listed(pid)[0]["exit_code"] == 1 and not landed(farm)


def test_a_right_that_is_withdrawn_while_a_build_waits_holds(client, project, farm):
    pid = project["id"]
    sid, box = farm.add(share="projects", project_ids=[pid])
    box.machine = box.machine.model_copy(update={"ready": False})
    check_waits(client, farm, pid, fallback="wait")
    farm.look()
    assert farm.listed(pid)[0]["reason"] == build_service.NO_SERVER
    client.patch(f"/api/build-servers/{sid}", json={"project_ids": []})
    box.machine = box.machine.model_copy(update={"ready": True})
    farm.look(2)
    assert not box.specs and farm.listed(pid)[0]["status"] == "queued"
    client.patch(f"/api/build-servers/{sid}", json={"share": "people", "user_ids": [client.get("/api/users").json()[0]["id"]]})  # the project's owner
    farm.look()
    assert len(box.specs) == 1


def test_the_switch_is_off_by_default_and_then_nothing_changes(client, project, farm):
    pid = project["id"]
    _, box = farm.add()
    team_with_branches(client, pid, ["feat-a"])
    land_tick(client)
    farm.look()
    assert len(farm.runner.check_specs) == 1 and not farm.runner.mirrors and not box.specs and not farm.listed(pid)


def test_a_cancelled_check_is_no_failure(client, project, farm):
    pid = project["id"]
    _, box = farm.add()
    build = check_waits(client, farm, pid)
    farm.look()
    assert client.post(f"/api/projects/{pid}/builds/{build['id']}/cancel").json()["end"] == "stopped"
    assert box.dropped == [key_of(farm)]
    land_tick(client)
    wait_for(lambda: idle(client, pid))
    assert not landed(farm) and not [a for a in assignments(client, pid) if "epair" in a["title"]]
    assert any("ended without a result: Cancelled by Admin." in t for t in inbox(client, pid))


def test_the_quick_check_at_hand_over_runs_there_too(client, project, farm):
    pid = project["id"]
    farm.switch(pid)
    _, box = farm.add()
    body = {"url": "https://gitlab.com/acme/api.git", "check_command": "./ci.sh", "quick_check_command": "cargo clippy"}
    assert client.post(f"/api/projects/{pid}/repositories", json=body).status_code == 201
    dev = make_member(client, pid)

    def hands_over(commit: str) -> str:
        farm.runner.branches["feat-a"] = commit
        chat(client, dev["id"], handed("feat-a"))
        wait_for(lambda: bool(client.app_ref.state.runs._job_waiters))
        farm.look()
        return box.specs[-1].id

    key = hands_over("a" * 40)
    spec = box.specs[-1]
    assert (spec.command, spec.slot, spec.seconds) == ("cargo clippy", f"agent-{dev['id']}", 600) and farm.runner.packs[-1].workspace.endswith("/dev")
    box.says(key, "warning: unused\n")
    box.ends(key, code=1)
    farm.look()
    job_tick(client)
    wait_for(lambda: idle(client, pid))
    assert "the quick check of api failed" in tool_results(client, dev["id"])[-1] and "warning: unused" in tool_results(client, dev["id"])[-1]
    box.ends(hands_over("b" * 40), "stopped", None)  # its time limit: not quick, but no failure
    farm.look()
    wait_for(lambda: idle(client, pid))
    assert "did not end within 10 min and was skipped" in tool_results(client, dev["id"])[-1]
    box.ends(hands_over("c" * 40))
    farm.look()
    job_tick(client)
    wait_for(lambda: idle(client, pid))
    assert "The quick check passed." in tool_results(client, dev["id"])[-1]
    land_tick(client)
    assert farm.runner.train_specs[-1].checked_heads == ["c" * 40]


def test_a_server_that_keeps_dropping_out_is_paused_longer_each_time(client, project, farm):
    sid, _ = farm.add()
    farm.look()
    state = lambda: client.get("/api/build-servers").json()[0]  # noqa: E731
    assert state()["state"] == "connected" and state()["memory_mb"] == 32000
    for _ in range(3):
        farm.leave(sid)
        farm.connect(sid)
    farm.look()
    assert state()["state"] == "paused" and "10 min" in state()["state_detail"]
    farm.set(BuildServer, {"paused_until": utcnow() - timedelta(seconds=1)})
    assert state()["state"] == "connected"
    for _ in range(3):
        farm.leave(sid)
        farm.connect(sid)
    assert "20 min" in state()["state_detail"]
    assert client.patch(f"/api/build-servers/{sid}", json={"enabled": True}).json()["state"] == "testing"
    farm.look()
    assert client.patch(f"/api/build-servers/{sid}", json={"enabled": False}).json()["state"] == "draining"


def test_what_is_deleted_leaves_nothing_behind(client, project, farm):
    pid = project["id"]
    sid, box = farm.add(share="projects", project_ids=[pid])
    check_waits(client, farm, pid)
    farm.look()
    assert client.delete(f"/api/build-servers/{sid}").status_code == 204
    assert farm.listed(pid)[0]["status"] == "queued" and box.dropped
    second, other = farm.add("Other box")
    farm.look()
    assert len(other.specs) == 1
    assert client.delete(f"/api/projects/{pid}").status_code == 204
    farm.look()
    assert other.dropped and other.gone_projects == [pid]


def test_neither_token_opens_the_others_socket(client, project, farm):
    builder = client.post("/api/build-servers", json={"name": "A"}).json()["token"]
    runner = client.post("/api/runners", json={"name": "B"}).json()["token"]
    hello = {"t": "hello", "protocol": 1, "version": "", "instance": "x"}
    for path, token in (("/api/build-servers/connect", runner), ("/api/runners/connect", builder), ("/api/build-servers/connect", "")):
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(path, headers={"authorization": f"Bearer {token}"}):
            pass
    for path, token, role in (("/api/build-servers/connect", builder, {}), ("/api/runners/connect", runner, {"role": "builder"})):
        with client.websocket_connect(path, headers={"authorization": f"Bearer {token}"}) as ws:
            ws.send_json({**hello, **role})
            assert ws.receive()["code"] == 4401
    with client.websocket_connect("/api/build-servers/connect", headers={"authorization": f"Bearer {builder}"}) as ws:
        ws.send_json({**hello, "role": "builder"})
        wait_for(lambda: any(s["name"] == "A" and s["state"] == "testing" for s in client.get("/api/build-servers").json()))


# --- people's own servers (#307) -------------------------------------------------------------------


def as_user(client, username: str) -> None:
    sign_in(client, username, f"{username}-password")


def servers_of(client, pid: int) -> dict[str, tuple[bool, bool]]:
    """name -> (foreign, chosen), as the project's settings show them."""
    return {s["name"]: (s["foreign"], s["chosen"]) for s in client.get(f"/api/projects/{pid}/builds/settings").json()["servers"]}


def test_who_sees_and_manages_a_persons_own_server(client, project):
    pid, users = project["id"], {name: new_user(client, name) for name in ("olga", "sam", "vera")}
    client.put(f"/api/projects/{pid}/members/{users['olga']['id']}", json={"role": "member"})
    client.put(f"/api/projects/{pid}/members/{users['vera']['id']}", json={"role": "viewer"})
    other = client.post("/api/projects", json={"name": "Other"}).json()["id"]
    _add(client, name="House")
    as_user(client, "olga")
    made = _add(client, name="Olga's", user_ids=[users["olga"]["id"], users["sam"]["id"]], project_ids=[pid])
    server, sid = made["server"], made["server"]["id"]
    assert (server["owner_id"], server["owner_name"], server["mine"], server["share"]) == (users["olga"]["id"], "Olga", True, "private")
    assert (server["user_ids"], server["project_ids"]) == ([users["sam"]["id"]], [pid])
    assert [s["name"] for s in client.get("/api/build-servers").json()] == ["Olga's"]
    assert client.patch(f"/api/build-servers/{sid}", json={"project_ids": [other]}).status_code == 404  # not a project of theirs
    assert client.patch(f"/api/build-servers/{sid}", json={"share": "people"}).json()["share"] == "people"
    house = sid - 1
    # Shared or not: to anyone else it is not there, and neither is the installation's.
    for name, target in (("olga", house), ("sam", sid), ("vera", sid), ("sam", house)):
        as_user(client, name)
        for method, path in (("PATCH", ""), ("POST", "/token"), ("DELETE", "")):
            assert client.request(method, f"/api/build-servers/{target}{path}", json={"share": "all"} if method == "PATCH" else None).status_code == 404
    assert client.get("/api/build-servers").json() == []
    as_user(client, "vera")
    assert client.post("/api/build-servers", json={"name": "V", "project_ids": [pid]}).status_code == 404  # she only watches there
    assert client.get(f"/api/projects/{pid}/builds/settings").status_code == 403
    for _ in range(build_service.MAX_OWN):
        _add(client)
    assert client.post("/api/build-servers", json={"name": "One more"}).status_code == 400
    as_admin(client)
    shown = {s["name"]: s for s in client.get("/api/build-servers").json()}
    assert shown["House"]["owner_id"] is None and not shown["Olga's"]["mine"] and shown["Olga's"]["owner_name"] == "Olga"
    assert client.patch(f"/api/build-servers/{house}", json={"share": "private"}).status_code == 400
    assert client.delete(f"/api/build-servers/{sid}").status_code == 204


def test_a_foreign_server_gets_nothing_before_the_projects_owner_chose_it(client, project, farm):
    pid = project["id"]
    check_waits(client, farm, pid, fallback="wait")
    olga = new_user(client, "olga")
    client.put(f"/api/projects/{pid}/members/{olga['id']}", json={"role": "owner"})  # by role: it is still the admin's project
    as_user(client, "olga")
    events = client.portal.call(_listen, personal(olga["id"]))
    sid, box = farm.add("Olga's", share="all")
    assert not events.empty()
    assert client.put(f"/api/projects/{pid}/builds/settings", json={"chosen_servers": [sid]}).status_code == 403  # her own machine
    as_admin(client)
    assert servers_of(client, pid) == {"Olga's": (True, False)}
    farm.look(2)
    assert not box.specs and farm.listed(pid)[0]["status"] == "queued"
    assert "choose" in client.get(f"/api/projects/{pid}/builds/settings").json()["servers_reason"]
    assert client.put(f"/api/projects/{pid}/builds/settings", json={"chosen_servers": [sid + 1]}).status_code == 400
    farm.switch(pid, fallback="wait", chosen_servers=[sid])
    farm.switch(pid, fallback="wait")  # a form that does not know the field changes nothing
    farm.look()
    (spec,) = box.specs
    # No longer shared: what runs there ends, nothing new starts, and sharing it again does not bring it back.
    as_user(client, "olga")
    client.patch(f"/api/build-servers/{sid}", json={"share": "private"})
    box.ends(spec.id)
    farm.look()
    as_admin(client)
    assert farm.listed(pid)[0]["end"] == "exited" and servers_of(client, pid) == {}
    client.patch(f"/api/build-servers/{sid}", json={"share": "projects", "project_ids": [pid]})
    assert servers_of(client, pid) == {"Olga's": (True, False)}


async def _listen(channel: int) -> asyncio.Queue:
    return bus.subscribe(channel)


def test_what_ends_the_use_of_a_persons_server(client, project, farm):
    pid = project["id"]
    check_waits(client, farm, pid, fallback="wait")
    olga, sam = new_user(client, "olga"), new_user(client, "sam")
    uid = olga["id"]
    settings, member = f"/api/projects/{pid}/builds/settings", f"/api/projects/{pid}/members/{uid}"

    def share() -> int:
        as_admin(client)
        assert client.put(member, json={"role": "member"}).status_code == 200
        as_user(client, "olga")
        mine = client.get("/api/build-servers").json()
        sid = mine[0]["id"] if mine else farm.add("Olga's")[0]
        assert client.patch(f"/api/build-servers/{sid}", json={"share": "projects", "project_ids": [pid]}).status_code == 200
        as_admin(client)
        farm.switch(pid, chosen_servers=[sid])
        assert client.get(settings).json()["chosen_servers"] == [sid]
        return sid

    def ended(sid: int) -> bool:
        return client.get(settings).json()["chosen_servers"] == [] and client.get("/api/build-servers").json()[0]["project_ids"] == []

    sid = share()
    client.put(member, json={"role": "viewer"})
    assert ended(sid)
    share()
    client.delete(member)
    assert ended(sid)
    share()
    client.patch(f"/api/users/{uid}", json={"enabled": False})
    client.patch(f"/api/users/{uid}", json={"enabled": True})
    assert servers_of(client, pid) == {"Olga's": (True, False)}
    # The new owner did not choose what the one before did, and what is theirs now needs no choice.
    share()
    assert client.put(f"/api/projects/{pid}/owner/{sam['id']}").status_code == 200
    assert servers_of(client, pid) == {"Olga's": (True, False)}
    client.put(f"/api/projects/{pid}/owner/{uid}")
    assert servers_of(client, pid) == {"Olga's": (False, False)}
    # Olga goes, and her server with her: what runs there runs elsewhere.
    admin = next(u["id"] for u in client.get("/api/users").json() if u["is_admin"])
    assert client.put(f"/api/projects/{pid}/owner/{admin}").status_code == 200 and servers_of(client, pid) == {"Olga's": (True, False)}
    share()
    box = farm.boxes[sid]
    farm.look()
    assert len(box.specs) == 1
    assert client.delete(f"/api/users/{uid}").status_code == 204
    assert client.get("/api/build-servers").json() == [] and farm.listed(pid)[0]["status"] == "queued" and box.dropped
    assert servers_of(client, pid) == {}


def test_a_server_only_speaks_for_builds_it_was_given(client, project, farm):
    pid = project["id"]
    _, box = farm.add()
    liar_id, liar = farm.add("Liar", share="projects", project_ids=[])
    check_waits(client, farm, pid)
    farm.look()
    key = box.specs[0].id
    liar.builds[key], liar.out[key] = BuildState(phase="running", started_at=1000.0), b""
    liar.ends(key, code=0)
    farm.look(2)
    assert key in liar.dropped and key not in box.dropped and farm.listed(pid)[0]["status"] == "running"
    farm.set(Build, {"status": "queued", "server_id": None})
    liar.builds[key] = BuildState(phase="ended", end="exited", exit_code=0)
    farm.client.portal.call(farm.builds._compare, liar_id)
    assert farm.listed(pid)[0]["status"] == "queued"


def test_a_server_that_goes_silent_or_never_ends_loses_the_build(client, project, farm):
    pid = project["id"]
    sid, box = farm.add()
    check_waits(client, farm, pid)
    farm.look(2)

    async def mute() -> None:
        raise RunnerError("it does not answer")

    known, box.known = box.known, mute
    farm.look()
    assert farm.listed(pid)[0]["status"] == "running"
    farm.builds._silent[sid] = time.monotonic() - queue.SILENT_SECONDS
    client.portal.call(farm.builds._all_lost, sid)
    assert "gone" in farm.listed(pid)[0]["reason"]
    box.known = known
    farm.look(2)
    farm.set(Build, {"seconds": 60, "started_at": utcnow() - timedelta(hours=1)})
    farm.look()
    assert len(box.specs) == 2 and client.portal.call(_fails, pid)["runner"]  # lost twice: now the project's runner


async def _fails(pid: int) -> dict:
    async with sessionmaker()() as s:
        return await s.scalar(select(Build.fails).where(Build.project_id == pid))


def test_answers_of_a_server_are_cut_to_what_they_may_be(client):
    said: dict[str, object] = {}

    async def answer(request: httpx.Request) -> httpx.Response:
        async def body():
            data = said[request.url.path]
            for _ in range(1000 if data is ... else 1):
                yield b"x" * 65536 if data is ... else data if isinstance(data, bytes) else json.dumps(data).encode()

        return httpx.Response(200, content=body(), headers=said.get("headers"))

    builder = BuilderClient(httpx.MockTransport(answer))
    call = client.portal.call
    said["/status"] = {"ready": True, "problem": "a\x00b" * 1000, "cpus": 10**400, "memory_mb": -5, "disk_free_gb": float("nan"), "disk_total_gb": float("inf"), "warm": {"1": ["../x", "checks"]}}
    status = call(builder.status)
    assert (len(status.problem), "\x00" in status.problem, status.memory_mb, status.disk_free_gb, status.disk_total_gb, status.warm) == (500, False, 0, 0, 0, {1: ["checks"]})
    assert status.cpus == 4096
    key = "a" * 32
    lie = {"phase": "ended", "end": "exited", "exit_code": 2**40, "output_bytes": 2**60, "started_at": 1e300, "finished_at": float("nan"), "peak_memory_mb": 2**60, "results_bytes": 2**50}
    said["/builds"] = {"builds": {"../../projects/1": lie, key: lie}}
    known = call(builder.known)
    state = known[key]
    assert list(known) == [key] and state.exit_code == 1 and state.started_at is state.finished_at is None
    assert state.output_bytes <= 80 * 2**20 and state.peak_memory_mb < 2**31 and state.results_bytes == 0 and state.results_error
    said["/builds/heads"] = {"have": ["--upload-pack=x", "b" * 40]}
    assert call(builder.heads, BuildHeadsSpec(project=1, repository=1)).have == ["b" * 40]
    for wrong in (..., b"no json", [1]):  # far too much, or nothing of the kind
        said["/builds"] = wrong
        with pytest.raises(RunnerError):
            call(builder.known)
    said[f"/builds/{key}/output"] = b"y" * 11
    with pytest.raises(RunnerError):
        call(builder.output, key, 0, 10)
    said["headers"] = {"content-encoding": "gzip"}
    with pytest.raises(RunnerError):
        call(builder.status)


def test_a_server_cannot_fill_the_apps_memory_with_what_nobody_reads():
    async def nothing(_frame) -> None:
        pass

    async def run() -> None:
        tunnel = Tunnel(nothing, 1)
        tunnel.unread_most = 100_000
        stream, _ = tunnel._open()
        frame = pack(stream, DATA, b"z" * 60_000)
        tunnel.feed(frame)
        tunnel.taken(stream, 60_000)
        tunnel.feed(frame)
        with pytest.raises(TunnelClosed):
            tunnel.feed(frame)

    asyncio.run(run())


# --- no build server is left, and the manager hears it (#317) -------------------------------------


class Watched:
    """What the manager was told about the project's build servers, with clocks that can be moved on."""

    def __init__(self, client, farm: Farm, pid: int) -> None:
        self.client, self.farm, self.pid = client, farm, pid

    def later(self, seconds: float) -> None:
        self.farm.look()
        watch = self.farm.builds.watch
        watch._without = {k: (at - seconds, since) for k, (at, since) in watch._without.items()}
        watch._with = {k: at - seconds for k, at in watch._with.items()}
        self.farm.look()

    def told(self) -> list[str]:
        async def texts() -> list[str]:
            async with sessionmaker()() as s:
                q = select(InboxItem.text).join(Agent, Agent.id == InboxItem.agent_id).where(Agent.project_id == self.pid, Agent.is_manager).order_by(InboxItem.id)
                return [t for t in await s.scalars(q) if "usable build server" in t]

        return self.client.portal.call(texts)


@pytest.fixture
def watched(client, project, farm) -> Watched:
    return Watched(client, farm, project["id"])


def test_the_manager_hears_once_that_no_server_is_left_and_once_that_one_is_back(client, watched):
    farm, pid = watched.farm, watched.pid
    first, _ = farm.add("Big \n box")
    second, _ = farm.add("Small box")
    farm.switch(pid)
    farm.look()
    farm.leave(first)
    watched.later(400)
    assert watched.told() == []  # one is left
    farm.leave(second)
    watched.later(100)
    assert watched.told() == []
    farm.connect(second)  # a short break, or its update
    farm.look()
    farm.leave(second)
    watched.later(250)
    farm.restart()  # the servers get time to connect again
    watched.later(250)
    assert watched.told() == []
    watched.later(100)
    farm.restart()
    watched.later(1000)
    (text,) = watched.told()
    assert '"Small box": it is offline' in text and "Big" not in text and " UTC. " in text and "at most 2 at once" in text
    wait_for(lambda: [r["trigger"] for r in runs_of(client, pid)] == ["wake"])
    farm.connect(first)
    watched.later(100)
    assert len(watched.told()) == 1
    watched.later(250)
    watched.later(1000)
    assert len(watched.told()) == 2 and '"Big box"), after' in watched.told()[1]


def test_a_server_that_comes_and_goes_makes_no_series(client, watched):
    farm = watched.farm
    server, _ = farm.add()
    farm.switch(watched.pid)
    farm.look()
    for _ in range(6):
        farm.leave(server)
        watched.later(400)
        farm.set(BuildServer, {"paused_until": None})
        farm.connect(server)
        watched.later(1200)
    assert len(watched.told()) == 3 and "stayed for a while" in watched.told()[2]  # gone, back, gone


@pytest.mark.parametrize("how, why", [("removed", "it was removed or is no longer shared"), ("unshared", "it is no longer shared"), ("off", "it was switched off"), ("paused", "it is paused")])
def test_why_the_last_server_is_gone(client, watched, how, why):
    farm = watched.farm
    server, _ = farm.add()
    farm.switch(watched.pid, fallback="wait")
    farm.look()
    if how == "removed":
        assert client.delete(f"/api/build-servers/{server}").status_code == 204
    elif how == "paused":
        farm.set(BuildServer, {"paused_until": utcnow() + timedelta(hours=1)})
    else:
        client.patch(f"/api/build-servers/{server}", json={"enabled": False} if how == "off" else {"share": "projects", "project_ids": []})
    watched.later(400)
    (text,) = watched.told()
    assert f'"Big box": {why}' in text and "They wait until one is usable again" in text


def test_nothing_is_told_without_a_server_before_or_with_the_switch_off(client, watched):
    farm = watched.farm
    farm.switch(watched.pid)
    watched.later(400)
    server, _ = farm.add()
    farm.look()
    client.put(f"/api/projects/{watched.pid}/builds/settings", json={"enabled": False})
    farm.leave(server)
    watched.later(400)
    farm.switch(watched.pid)
    watched.later(400)
    assert watched.told() == []


def test_manager_and_author_see_why_a_quick_check_waits(client, project, farm, monkeypatch):
    pid = project["id"]
    farm.switch(pid)
    client.post(f"/api/projects/{pid}/repositories", json={"url": "https://gitlab.com/acme/api.git", "check_command": "./ci.sh", "quick_check_command": "cargo clippy"})
    client.put("/api/settings", json={"values": {"builds_on_runner": 0}})
    monkeypatch.setattr("plainboard.tools.flow.QUICK_CHECK_SECONDS", 1)
    dev = make_member(client, pid)
    farm.runner.branches["feat"] = "a" * 40
    chat(client, dev["id"], handed("feat"))
    wait_for(lambda: farm.listed(pid))
    farm.look()
    wait_for(lambda: idle(client, pid))
    assert "has not started: Waits for a free place on the project's runner" in tool_results(client, dev["id"])[-1]
    manager = next(a for a in client.get(f"/api/projects/{pid}/agents").json() if a["is_manager"])
    chat(client, manager["id"], "TOOL list_jobs {}")
    wait_for(lambda: idle(client, pid) and tool_results(client, manager["id"]))
    assert "Dev" in tool_results(client, manager["id"])[-1] and "its build has not started: Waits for a free place" in tool_results(client, manager["id"])[-1]


def test_the_managers_turn_says_why_a_check_run_waits(client, project, farm):
    check_waits(client, farm, project["id"], fallback="wait")
    farm.look()

    async def lines() -> list[str]:
        async with sessionmaker()() as s:
            return (await board_service.in_flight(s, project["id"]))[0]

    (line,) = client.portal.call(lines)
    assert "its check run has not started" in line and build_service.NOT_SHARED in line
