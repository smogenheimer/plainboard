"""The review gate (#31): a train that passed its checks waits for the user's review before it lands."""

from conftest import idle, wait_for
from test_flow import finish_check, land_tick, last_update, pid_of, team_with_branches


def tie_to_ticket(client, pid: int) -> dict:
    """The handed-over branches belong to one ticket (as when a member works on it)."""
    from plainboard.db import sessionmaker
    from plainboard.models import Landing
    from sqlalchemy import update

    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Main menu", "status": "in_progress"}).json()

    async def tie():
        async with sessionmaker()() as s:
            await s.execute(update(Landing).values(task_id=task["id"]))
            await s.commit()

    client.portal.call(tie)
    return task


def gate(client, pid: int) -> None:
    (repo,) = client.get(f"/api/projects/{pid}/repositories").json()
    assert client.patch(f"/api/repositories/{repo['id']}", json={"review_gate": True}).status_code == 200


def review_of(client, task_id: int) -> dict:
    (review,) = [d for d in client.get(f"/api/tasks/{task_id}").json()["decisions"] if d["kind"] == "review"]
    return review


def test_a_green_train_lands_only_after_the_user_approves(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a", "feat-b"])
    gate(client, pid)
    task = tie_to_ticket(client, pid)
    land_tick(client)
    finish_check(client, fake)
    assert fake.land_specs == []  # passed, but waits
    review = review_of(client, task["id"])
    assert review["status"] == "open" and [o["label"] for o in review["options"]] == ["Land it", "Send back"]
    assert "feat-a" in review["details"] and "feat-b" in review["details"]
    issues = client.get("/api/status").json()["issues"]
    assert any(i["code"] == "review_waiting" for i in issues)

    land_tick(client)
    assert fake.land_specs == [] and len(fake.check_specs) == 1  # still waiting, no new check run
    assert client.post(f"/api/decisions/{review['id']}/answer", json={"option_index": 0}).status_code == 200
    land_tick(client)
    wait_for(lambda: idle(client, pid_of(client)))
    (landed,) = fake.land_specs
    assert sorted(landed.delete_branches) == ["feat-a", "feat-b"]
    assert "Landed on main in api" in last_update(fake)


def test_sent_back_the_branches_go_to_their_authors_with_the_note(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"])
    gate(client, pid)
    task = tie_to_ticket(client, pid)
    land_tick(client)
    finish_check(client, fake)
    review = review_of(client, task["id"])
    assert client.post(f"/api/decisions/{review['id']}/answer", json={"option_index": 1, "text": "The button is too small on phones"}).status_code == 200
    land_tick(client)
    wait_for(lambda: idle(client, pid))
    assert fake.land_specs == []
    rework = [a for a in client.get(f"/api/projects/{pid}/assignments").json() if a["title"] == "Rework branch feat-a"]
    assert rework and "The button is too small on phones" in rework[0]["instructions"]


def test_without_the_gate_nothing_changes(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"])
    tie_to_ticket(client, pid)
    land_tick(client)
    finish_check(client, fake)
    assert len(fake.land_specs) == 1
