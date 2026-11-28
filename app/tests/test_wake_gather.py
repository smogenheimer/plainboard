"""A manager's wake-up gathers updates briefly (#32): reports one after the other share one turn; a person's answer does not wait."""

import time

from conftest import agents_by_slug, idle, wait_for
from plainboard_protocol import JobState
from test_orchestration import job_tick, runner, start_job


def test_updates_close_together_share_one_wake_up(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    start_job(client, manager["id"], "cargo build")
    wait_for(lambda: idle(client, pid))
    start_job(client, manager["id"], "cargo test")
    wait_for(lambda: idle(client, pid))
    first, second = runner(client).job_specs[-2:]
    assert client.put("/api/settings", json={"values": {"wake_gather_seconds": 1.5}}).status_code == 200
    before = len(runner(client).specs)

    runner(client).jobs[first.id] = JobState(running=False, exit_code=0, log_path="/jobs/a.log", tail="built")
    job_tick(client)
    time.sleep(0.5)
    assert len(runner(client).specs) == before  # still gathering
    runner(client).jobs[second.id] = JobState(running=False, exit_code=1, log_path="/jobs/b.log", tail="1 failed")
    job_tick(client)
    wait_for(lambda: len(runner(client).specs) == before + 1 and idle(client, pid), timeout=10)
    prompt = runner(client).specs[-1].prompt
    assert "cargo build" in prompt and "cargo test" in prompt  # one turn read both
    time.sleep(2)
    assert len(runner(client).specs) == before + 1


def test_a_persons_answer_wakes_the_manager_at_once(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    assert client.put("/api/settings", json={"values": {"wake_gather_seconds": 60}}).status_code == 200
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Menu", "status": "review"}).json()
    client.patch(f"/api/tasks/{task['id']}", json={"user_action": "Test it on a phone"})
    (action,) = client.get(f"/api/tasks/{task['id']}").json()["decisions"]
    before = len(runner(client).specs)
    started = time.monotonic()
    assert client.post(f"/api/decisions/{action['id']}/answer", json={"text": ""}).status_code == 200
    wait_for(lambda: len(runner(client).specs) == before + 1 and idle(client, pid), timeout=10)
    assert time.monotonic() - started < 10  # far less than the 60 s it would have gathered
    assert agents_by_slug(client, pid)["manager"]["id"] == manager["id"]
