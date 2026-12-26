"""Agents' own builds (#303): what ``pb-build`` asks, and what becomes of its build. The command itself is tested in
the runner (test_build_command.py); here its questions come from the test."""

from __future__ import annotations

import time

import pytest
from sqlalchemy import select
from test_build_servers import Farm, farm  # noqa: F401 - the fixture
from test_flow import make_member

from plainboard.db import sessionmaker
from plainboard.models import Agent, Build, Job, JobStatus, Project
from plainboard.orchestration import agent_builds
from plainboard.security import sign_builds_token
from plainboard.services import agents as agent_service
from plainboard.services import builds as build_service

COMMIT = "ab" * 20


class Command:
    """One call of pb-build in a job of the agent's."""

    count = 0

    def __init__(self, farm: Farm, agent_id: int, token: str) -> None:
        Command.count += 1
        self.farm, self.token, self.id = farm, token, f"{Command.count:016x}"
        self.agent_id = agent_id

    def ask(self, method: str = "GET", path: str = "", **more):
        return self.farm.client.request(method, f"/api/internal/builds{path}", headers={"Authorization": f"Bearer {self.token}"}, **more)

    def start(self, command: str = "make", folders=("api",), **more):
        return self.ask("POST", json={"id": self.id, "command": command, "sources": [{"folder": f, "commit": COMMIT} for f in folders], **more})

    def state(self) -> dict:
        resp = self.ask("GET", f"/{self.id}")
        assert resp.status_code == 200, resp.text
        return resp.json()

    def end(self, **body) -> None:
        assert self.ask("POST", f"/{self.id}/end", json=body).status_code == 204


@pytest.fixture
def desk(client, project, farm):  # noqa: F811
    """An agent with two repositories, and calls of the command in jobs of its own."""

    class Desk:
        pid = project["id"]

        def __init__(self) -> None:
            for name in ("api", "lib"):
                assert client.post(f"/api/projects/{self.pid}/repositories", json={"name": name, "url": f"https://github.com/acme/{name}.git"}).status_code < 300
            self.agent_id = make_member(client, self.pid, "Dev")["id"]
            self.farm = farm

        def job(self, command: str = "pb-build -- make") -> tuple[str, dict]:
            """The job's id on the runner and the environment it got."""

            async def begin() -> str:
                runs = client.app_ref.state.runs
                async with sessionmaker()() as s:
                    job = await runs.start_job(s, await s.get(Project, self.pid), await s.get(Agent, self.agent_id), command)
                    return job.runner_id

            key = client.portal.call(begin)
            return key, farm.runner.job_specs[-1].env

        def command(self) -> Command:
            key, env = self.job()
            made = Command(farm, self.agent_id, env["PLAINBOARD_BUILDS"])
            made.job = key
            return made

        def listed(self) -> list[dict]:
            return farm.listed(self.pid)

    return Desk()


def test_a_build_with_its_neighbour_runs_on_a_server_and_brings_files_back(client, desk):
    farm = desk.farm
    _, box = farm.add()
    farm.switch(desk.pid)
    call = desk.command()
    first = call.start("make app", ("api", "lib"), subdir="src", results=["target/app"], env={"MODE": "fast"})
    assert first.status_code == 200 and first.json()["do"] == "wait" and first.json()["log_path"] == f"/jobs/{call.id}.log"
    assert call.start("make app").status_code == 200 and len(desk.listed()) == 1  # asked twice, one build
    farm.look()
    (spec,) = box.specs
    assert (spec.id, spec.command, spec.slot, spec.subdir, spec.results, spec.env, spec.cwd) == (call.id, "make app", f"agent-{desk.agent_id}", "src", ["target/app"], {"MODE": "fast"}, "api")
    assert [(s.folder, s.commit) for s in spec.sources] == [("api", COMMIT), ("lib", COMMIT)]
    assert [(p.folder, p.train) for p in farm.runner.packs] == [("api", None), ("lib", None)] and farm.runner.packs[0].workspace.endswith("/dev")
    shown = desk.listed()[0]
    assert (shown["kind"], shown["agent"], shown["command"], shown["server"]) == ("agent", "Dev", "make app", "Big box")
    box.says(call.id, "compiling\n")
    box.ends(call.id, code=3)
    farm.look()
    assert farm.runner.mirrors[call.id] == b"compiling\n"
    state = call.state()
    assert state["do"] == "results" and desk.listed()[0]["status"] == "running" and not box.dropped  # not over before the files are there
    whole = call.ask("GET", f"/{call.id}/results?log=0&offset=4")
    size = len(box.archive)
    box.builds[call.id] = box.builds[call.id].model_copy(update={"results_bytes": size})
    farm.look()
    whole = call.ask("GET", f"/{call.id}/results?log=0&offset=4")
    assert whole.content == box.archive[4:] and whole.headers["x-size"] == str(size)
    assert call.ask("GET", f"/{call.id}/results?log=1").status_code == 409
    call.end(log=0)
    farm.look()
    done = call.state()
    assert (done["do"], done["end"], done["exit_code"]) == ("done", "exited", 3) and box.dropped == [call.id]


def test_a_lost_server_starts_it_anew_elsewhere_even_when_only_the_files_were_missing(client, desk):
    farm = desk.farm
    one, box = farm.add()
    farm.switch(desk.pid)
    call = desk.command()
    call.start(results=["app"])
    farm.look()
    box.says(call.id, "half\n")
    box.ends(call.id)
    farm.look()
    assert call.state()["do"] == "results"
    farm.leave(one, seconds=500)
    _, other = farm.add("Second")
    farm.look(2)
    state = call.state()
    assert (state["do"], state["log"]) == ("wait", 1) and farm.runner.mirrors[call.id] == b"" and other.specs[0].id == call.id
    call.end(log=0)  # for the attempt that no longer counts
    other.ends(call.id, code=0)
    farm.look()
    assert call.state()["do"] == "results"
    call.end(log=1)
    farm.look()
    assert call.state()["end"] == "exited" and desk.listed()[0]["attempts"] == 2


def test_without_a_server_the_command_runs_it_in_its_turn(client, desk):
    farm = desk.farm
    farm.switch(desk.pid)
    calls = [desk.command() for _ in range(3)]
    for call in calls:
        assert call.start().json()["do"] == "wait"
    farm.look()
    assert [c.state()["do"] for c in calls] == ["local", "local", "wait"]  # few places
    assert not any(spec.id == calls[0].id for spec in farm.runner.job_specs)
    calls[0].end(exit_code=2)
    assert (calls[0].state()["do"], calls[0].state()["exit_code"]) == ("done", 2) and not farm.runner.jobs[calls[0].id].running
    farm.look()
    assert calls[2].state()["do"] == "local"
    client.post(f"/api/projects/{desk.pid}/builds/{desk.listed()[0]['id']}/cancel")
    ended = [c.state() for c in calls[1:] if c.state()["do"] == "done"]
    assert [(e["end"], e["reason"].startswith("Cancelled by")) for e in ended] == [("stopped", True)]
    farm.switch(desk.pid, fallback="wait")
    waits = desk.command()
    waits.start()
    farm.look()
    assert waits.state()["do"] == "wait"


def test_with_the_switch_off_nothing_changes(client, desk):
    farm = desk.farm
    _, env = desk.job()
    assert set(env) == {"PLAINBOARD_AGENT"}
    farm.switch(desk.pid)
    call = desk.command()
    client.put(f"/api/projects/{desk.pid}/builds/settings", json={"enabled": False})
    assert call.start().status_code == 404 and desk.listed() == []


def test_only_the_agent_itself_while_its_turn_or_job_goes_on(client, desk):
    farm = desk.farm
    farm.add()
    farm.switch(desk.pid)
    call, other = desk.command(), desk.command()
    call.start()
    other.id = call.id
    assert other.ask("GET", f"/{call.id}").status_code == other.ask("DELETE", f"/{call.id}").status_code == 404
    assert client.get("/api/internal/builds/x", headers={"Authorization": "Bearer nonsense"}).status_code == 401
    assert call.start(folders=("elsewhere",)).status_code == 200  # known already: no second look
    stranger = desk.command()
    assert stranger.start(folders=("elsewhere",)).status_code == 404
    assert stranger.start(results=["../x"]).status_code == stranger.start(subdir="/etc").status_code == 422
    early = Command(farm, desk.agent_id, client.portal.call(_sign, "job:beef", desk.agent_id))
    assert early.start().status_code == 503  # its job is not written down yet
    farm.look()
    farm.set(Job, {"status": JobStatus.STOPPED}, Job.runner_id == call.job)
    assert call.ask("GET", f"/{call.id}").status_code == 401
    farm.look()
    (build,) = [b for b in desk.listed() if b["status"] == "done"]
    assert (build["end"], build["reason"]) == ("stopped", "The turn or job it belongs to is over.") and farm.boxes.popitem()[1].dropped == [call.id]


async def _sign(owner: str, agent_id: int) -> str:
    return sign_builds_token(owner, agent_id)


def test_a_restart_of_the_app_loses_no_build_and_a_silent_command_ends(client, desk, monkeypatch):
    farm = desk.farm
    _, box = farm.add()
    farm.switch(desk.pid)
    call = desk.command()
    call.start()
    farm.look()
    farm.restart()
    farm.connect(next(iter(farm.boxes)))
    farm.look()
    assert call.state()["do"] == "wait" and len(box.specs) == 1
    farm.builds.agents._heard[call.id] = time.monotonic() - agent_builds.SILENT_SECONDS - 1
    farm.look()
    assert call.state()["end"] == "stopped" and call.id in box.dropped


def test_an_interrupted_command_cancels_and_old_servers_get_none(client, desk):
    farm = desk.farm
    server_id, box = farm.add()
    farm.switch(desk.pid, fallback="wait")
    call = desk.command()
    call.start()
    farm.builds.servers.hello[server_id]["features"] = ["flow"]
    farm.look()
    assert box.specs == []
    assert call.ask("DELETE", f"/{call.id}").status_code == 204
    assert desk.listed()[0]["reason"] == "The command was interrupted."


def test_a_secret_the_project_did_not_release_stays_on_the_runner(client, desk):
    farm = desk.farm
    _, box = farm.add()
    for name, value in (("NPM_KEY", "released-value"), ("DEPLOY", "hush-hush-hush")):
        client.post(f"/api/projects/{desk.pid}/secrets", json={"name": name, "value": value})
    farm.switch(desk.pid, secrets=["NPM_KEY"], fallback="wait")
    fine, by_value, by_name, in_line, unfit = (desk.command() for _ in range(5))
    fine.start(env={"NPM_KEY": "released-value", "A": "b", "PLAINBOARD_BUILD": "x"})
    by_value.start(env={"KEY": "x hush-hush-hush"})
    farm.look()
    assert box.specs[0].env == {"NPM_KEY": "released-value", "A": "b"} and by_value.state()["do"] == "local"
    by_name.start(env={"GH_TOKEN": "abc"})
    in_line.start("curl -H hush-hush-hush")
    farm.look()
    assert by_name.state()["do"] == "local" and in_line.state()["do"] == "wait" and len(box.specs) == 1
    by_name.end(exit_code=0)
    unfit.start(here="no snapshot")
    farm.look()
    by_value.end(exit_code=0)
    farm.look()
    assert in_line.state()["do"] == unfit.state()["do"] == "local" and "no snapshot" in unfit.state()["reason"]

    async def rows() -> str:
        async with sessionmaker()() as s:
            return str([(b.command, b.here) for b in await s.scalars(select(Build))])

    assert "hush" not in client.portal.call(rows) and "released-value" not in client.portal.call(rows)


def test_agents_hear_of_the_command_only_with_the_switch_on(client, desk):
    async def prompt() -> str:
        runs = client.app_ref.state.runs
        async with sessionmaker()() as s:
            turn = await runs.context.build_turn(s, project=await s.get(Project, desk.pid), agent=await s.get(Agent, desk.agent_id), conv=await agent_service.conversation_for(s, desk.agent_id), text="Hello", message_id=1)
            return turn.system_prompt

    assert "pb-build" not in client.portal.call(prompt)
    desk.farm.switch(desk.pid)
    assert "pb-build" in client.portal.call(prompt)


def test_similar_commands_start_from_what_the_last_ones_needed(client, desk):
    family = build_service.family
    assert family("cargo test -p api --release") == family("cd x && RUST_LOG=debug cargo test other::name") == "cargo test"
    assert (family("npm run build -- --x"), family("python -m pytest -q a.py"), family("/usr/bin/make -j8 && ./ci.sh")) == ("npm run build", "python -m pytest", "make; ci.sh")
    farm = desk.farm
    _, box = farm.add()
    farm.switch(desk.pid)
    call = desk.command()
    call.start("cargo test one")
    farm.look()
    box.ends(call.id)
    farm.look()
    for command, memory in (("cargo test one", 7200), ("cargo test --all", 7200), ("cargo doc", 7600)):
        call = desk.command()
        call.start(command)
        farm.look()
        assert box.specs[-1].memory_mb == memory
        box.ends(call.id)
        farm.look()


def test_a_waiting_command_hears_why_and_about_its_place(client, desk):
    farm = desk.farm
    server_id, _ = farm.add()
    farm.switch(desk.pid)
    farm.look()
    farm.leave(server_id, seconds=500)
    calls = [desk.command() for _ in range(4)]
    for call in calls:
        call.start()
    farm.look(2)
    third, last = calls[2].state(), calls[3].state()
    assert third["reason"] == build_service.RUNNER_FULL and third["detail"].startswith("2 builds are running there, at most 2 at once. It is about number 1 of 2 ")
    assert "number 2 of 2" in last["detail"] and calls[0].state()["detail"] == ""


def _ended_nowhere(call: Command) -> str:
    state = call.state()
    assert (state["do"], state["no_server"], state["exit_code"]) == ("done", True, None), state
    return state["reason"]


def test_no_local_never_runs_on_the_runner(client, desk, monkeypatch):
    farm = desk.farm
    farm.switch(desk.pid)
    none = desk.command()
    none.start(no_local=True)
    farm.look()
    assert _ended_nowhere(none) == "No build server is shared with this project."
    server_id, box = farm.add()
    client.patch(f"/api/build-servers/{server_id}", json={"limits": {"memory_mb": 4096}})
    farm.look()
    runs, waits = desk.command(), desk.command()
    for call in (runs, waits):
        call.start(no_local=True)
        farm.look()
        farm.set(Build, {"slot": "another"}, Build.key == runs.id)  # else the second waits for the agent's folder
    assert runs.state()["running"] and waits.state()["do"] == "wait"  # a busy server is waited for
    assert "1 build is running on" in waits.state()["detail"]
    monkeypatch.setattr("plainboard.orchestration.builds.GRACE_SECONDS", 30)
    farm.leave(server_id, seconds=5)
    farm.look()
    assert waits.state()["do"] == "wait"  # a short break of the line
    farm.leave(server_id, seconds=500)
    farm.look(3)
    assert _ended_nowhere(waits) == _ended_nowhere(runs) == build_service.NOT_READY
    assert not any(b["status"] != "done" for b in desk.listed())


def test_no_local_ends_where_only_the_runner_is_left(client, desk):
    farm = desk.farm
    _, box = farm.add()
    client.post(f"/api/projects/{desk.pid}/secrets", json={"name": "DEPLOY", "value": "hush-hush-hush"})
    farm.switch(desk.pid)
    secret, unfit = desk.command(), desk.command()
    first = secret.start(env={"DEPLOY": "hush-hush-hush"}, no_local=True).json()
    assert (first["do"], first["no_server"], first["reason"]) == ("done", True, "It uses DEPLOY, which is not released for builds.")
    assert unfit.start(here="no snapshot", no_local=True).json()["reason"] == "No snapshot." and desk.listed() == []
    for end, why in (("memory", "It needs more memory than any build server has."), ("access", "git asks for a sign-in")):
        call = desk.command()
        call.start(end, no_local=True)
        for _ in range(4):
            farm.look()
            if call.id in box.builds:
                box.ends(call.id, end, None)
        assert why in _ended_nowhere(call)
    assert not any(b["status"] != "done" for b in desk.listed())
