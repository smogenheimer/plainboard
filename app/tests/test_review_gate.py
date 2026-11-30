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


def test_a_branch_taken_off_a_waiting_train_withdraws_its_review_also_an_older_one(client, project):
    """Older trains have one review request that does not carry the train: the train points at it. Giving the
    train up left that request open, for a train that no longer exists."""
    from plainboard.db import sessionmaker
    from plainboard.models import Decision, Train
    from plainboard.services import landings
    from sqlalchemy import select, update

    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a", "feat-b"])
    gate(client, pid)
    task = tie_to_ticket(client, pid)
    land_tick(client)
    finish_check(client, fake)
    review = review_of(client, task["id"])
    assert review["status"] == "open"

    async def take_off() -> str:
        async with sessionmaker()() as s:
            train = (await s.scalars(select(Train).order_by(Train.id.desc()))).first()
            assert train.review_decision_id == review["id"]
            await s.execute(update(Decision).where(Decision.id == review["id"]).values(train_id=None))  # as an older train asked
            train.escalated = True  # it does not go on: its branches may be taken off
            await s.commit()
            landing = await landings.find(s, train.repository_id, "feat-a")
            return await landings.take_off(s, train, landing)

    assert "Its train was given up" in client.portal.call(take_off)
    assert review_of(client, task["id"])["status"] == "withdrawn"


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


def tie(client, branch: str, task_id: int) -> None:
    from plainboard.db import sessionmaker
    from plainboard.models import Landing
    from sqlalchemy import update

    async def run():
        async with sessionmaker()() as s:
            await s.execute(update(Landing).where(Landing.branch == branch).values(task_id=task_id))
            await s.commit()

    client.portal.call(run)


def upload(client, task_id: int, name: str, content: bytes = b"png") -> int:
    resp = client.post(f"/api/tasks/{task_id}/attachments", files={"files": (name, content, "image/png")})
    assert resp.status_code == 201, resp.text
    return resp.json()[0]["id"]


def test_the_review_shows_the_diff_summary_and_asks_on_every_ticket_of_the_train(client, project):
    from plainboard_protocol import BranchSummary, ChangedFile

    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a", "feat-b"])
    fake.summaries = {
        "feat-a": BranchSummary(files=[ChangedFile(path="app/menu.py", added=30, deleted=2)], file_count=1, insertions=30, deletions=2, subjects=["Add the main menu"]),
        "feat-b": BranchSummary(files=[ChangedFile(path="app/hud.py", added=4, deleted=1)], file_count=1, insertions=4, deletions=1, subjects=["Show the score"]),
    }
    gate(client, pid)
    menu = client.post(f"/api/projects/{pid}/tasks", json={"title": "Main menu", "status": "in_progress"}).json()
    hud = client.post(f"/api/projects/{pid}/tasks", json={"title": "Score in the HUD", "status": "in_progress"}).json()
    tie(client, "feat-a", menu["id"])
    tie(client, "feat-b", hud["id"])
    upload(client, menu["id"], "menu.png")
    current = upload(client, menu["id"], "menu.png", b"png2")  # the newer version: only it counts
    shot = upload(client, hud["id"], "hud.png")
    land_tick(client)
    finish_check(client, fake)
    assert fake.land_specs == []
    first, second = review_of(client, menu["id"]), review_of(client, hud["id"])
    for review in (first, second):
        assert review["status"] == "open"
        details = review["details"]
        assert "app/menu.py +30 -2" in details and "Add the main menu" in details and "app/hud.py +4 -1" in details and "Show the score" in details
        assert f"#{menu['number']} Main menu" in details and f"#{hud['number']} Score in the HUD" in details
    assert first["attachment_ids"] == [current] and second["attachment_ids"] == [shot]
    for task in (menu, hud):  # both wait for the user, not for the check
        assert client.get(f"/api/tasks/{task['id']}").json()["waiting_on"] == "you"

    # Answered on one ticket, answered on both: it lands once. Only the answered request keeps the reviewed
    # snapshot; the sibling did not show its evidence to this answer, so it closes without one.
    assert client.post(f"/api/decisions/{second['id']}/answer", json={"option_index": 0, "attachment_ids": [shot]}).status_code == 200
    assert review_of(client, menu["id"])["status"] == "answered" and review_of(client, menu["id"])["attachment_ids"] == []
    assert review_of(client, hud["id"])["attachment_ids"] == [shot]
    land_tick(client)
    wait_for(lambda: idle(client, pid_of(client)))
    (landed,) = fake.land_specs
    assert sorted(landed.delete_branches) == ["feat-a", "feat-b"]


def test_a_branch_without_a_ticket_waits_for_the_review_too(client, project):
    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a"])
    gate(client, pid)
    land_tick(client)
    finish_check(client, fake)
    assert fake.land_specs == []
    (ticket,) = [t for t in client.get(f"/api/projects/{pid}/tasks").json() if t["title"].startswith("Review: land feat-a")]
    review = review_of(client, ticket["id"])
    assert review["status"] == "open" and "feat-a" in review["details"]
    assert client.get(f"/api/tasks/{ticket['id']}").json()["waiting_on"] == "you"
    assert client.post(f"/api/decisions/{review['id']}/answer", json={"option_index": 0}).status_code == 200
    land_tick(client)
    wait_for(lambda: idle(client, pid_of(client)))
    assert len(fake.land_specs) == 1


def test_review_group_is_atomic_and_recovers_an_old_partial_group(client, project, monkeypatch):
    from plainboard.models import Decision
    from plainboard.services import decisions
    from plainboard.services.errors import ServiceError
    from sqlalchemy import delete
    from test_mcp_server import db

    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a", "feat-b"])
    gate(client, pid)
    first, second = [
        client.post(f"/api/projects/{pid}/tasks", json={"title": branch, "status": "in_progress"}).json()["id"]
        for branch in ("feat-a", "feat-b")
    ]
    tie(client, "feat-a", first)
    tie(client, "feat-b", second)
    land_tick(client)

    create = decisions.create

    async def fail_second(session, task, *args, **kwargs):
        if task.id == second:
            raise ServiceError("interrupted")
        return await create(session, task, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(decisions, "create", fail_second)
        finish_check(client, fake)
    assert all(not client.get(f"/api/tasks/{i}").json()["decisions"] for i in (first, second))

    land_tick(client)
    original = review_of(client, first)["id"]

    async def remove_second(s):
        await s.execute(delete(Decision).where(Decision.task_id == second))
        await s.commit()

    db(remove_second)
    land_tick(client)
    assert not fake.land_specs
    assert review_of(client, first)["id"] == original
    recovered = review_of(client, second)
    assert recovered["status"] == "open"
    assert client.post(f"/api/decisions/{original}/answer", json={"option_index": 0}).status_code == 200
    assert review_of(client, second)["status"] == "answered"
    db(remove_second)
    upload(client, second, "not-reviewed.png")
    land_tick(client)
    assert not fake.land_specs
    restored = review_of(client, second)
    assert restored["status"] == "answered" and restored["attachment_ids"] == []
    land_tick(client)
    assert len(fake.land_specs) == 1


def test_a_second_answer_to_a_train_cannot_overwrite_the_first(client, project):
    from plainboard.db import sessionmaker
    from plainboard.models import Decision
    from plainboard.services import decisions
    from plainboard.services.errors import ServiceError

    pid = project["id"]
    fake = team_with_branches(client, pid, ["feat-a", "feat-b"])
    gate(client, pid)
    first, second = [
        client.post(f"/api/projects/{pid}/tasks", json={"title": branch, "status": "in_progress"}).json()["id"]
        for branch in ("feat-a", "feat-b")
    ]
    tie(client, "feat-a", first)
    tie(client, "feat-b", second)
    land_tick(client)
    finish_check(client, fake)
    send_back, approve = review_of(client, first)["id"], review_of(client, second)["id"]

    async def race() -> str:
        async with sessionmaker()() as a, sessionmaker()() as b:
            # Both read the group as open, then the send-back commits before the approval tries to.
            one, two = await a.get(Decision, send_back), await b.get(Decision, approve)
            await decisions.answer(a, one, option_index=1, text="The button is too small")
            try:
                await decisions.answer(b, two, option_index=0)
            except ServiceError as exc:
                return str(exc)
            return ""

    assert client.portal.call(race) == "This decision is already closed"
    assert review_of(client, first)["status"] == "answered" and review_of(client, second)["status"] == "answered"
    land_tick(client)
    wait_for(lambda: idle(client, pid_of(client)))
    assert fake.land_specs == []  # the send-back stands; a late approval changed nothing
