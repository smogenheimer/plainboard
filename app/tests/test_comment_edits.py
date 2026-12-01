"""Editing comments (#35): its author edits their own, an owner of the project any; the edit is marked."""

from test_users import as_admin, new_user, sign_in


def test_the_rule_of_the_comment_route_lets_members_through():
    from plainboard.models import Task
    from plainboard.services.access import Need, rule_for

    rule = rule_for("/api/tasks/{task_id}/comments/{comment_id}")
    assert rule.table is Task and rule.write == Need.MEMBER and rule.read == Need.VIEWER


def test_an_author_and_an_owner_edit_a_comment_others_do_not(client, project):
    pid = project["id"]
    luchs, otto, vera, olga = (new_user(client, n) for n in ("luchs", "otto", "vera", "olga"))
    for user, role in ((luchs, "member"), (otto, "member"), (vera, "viewer"), (olga, "owner")):
        assert client.put(f"/api/projects/{pid}/members/{user['id']}", json={"role": role}).status_code == 200
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Logo"}).json()
    by_admin = client.post(f"/api/tasks/{task['id']}/comments", json={"body": "From the admin"}).json()

    sign_in(client, "luchs", "luchs-password")
    comment = client.post(f"/api/tasks/{task['id']}/comments", json={"body": "First @otto"}).json()
    assert comment["author_user_id"] == luchs["id"] and comment["edited_at"] is None
    url = f"/api/tasks/{task['id']}/comments/{comment['id']}"
    edited = client.patch(url, json={"body": "Second @otto"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["body"] == "Second @otto" and edited.json()["edited_at"] and edited.json()["edited_by"] == "Luchs"
    assert client.patch(f"/api/tasks/{task['id']}/comments/{by_admin['id']}", json={"body": "x"}).status_code == 403  # not theirs
    assert client.patch(url, json={"body": ""}).status_code == 422

    sign_in(client, "otto", "otto-password")
    assert client.get("/api/mentions").json()["unread"] == 1  # the edit mentions nobody again
    assert client.patch(url, json={"body": "Otto's"}).status_code == 403
    sign_in(client, "vera", "vera-password")
    assert client.patch(url, json={"body": "Vera's"}).status_code == 403

    sign_in(client, "olga", "olga-password")
    assert client.patch(url, json={"body": "Fixed by the owner"}).json()["edited_by"] == "Olga"
    other = client.post(f"/api/projects/{pid}/tasks", json={"title": "Other"}).json()
    assert client.patch(f"/api/tasks/{other['id']}/comments/{comment['id']}", json={"body": "x"}).status_code == 404  # not on that ticket

    as_admin(client)
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert [c["body"] for c in detail["comments"]] == ["From the admin", "Fixed by the owner"]


def test_an_owner_edits_system_comments_and_an_author_only_their_own(client, project):
    import importlib

    from sqlalchemy import select

    from plainboard.db import sessionmaker
    from plainboard.models import Comment, Task, User
    from plainboard.services import board

    mia = new_user(client, "mia")
    assert client.put(f"/api/projects/{project['id']}/members/{mia['id']}", json={"role": "member"}).status_code == 200
    task_id = client.post(f"/api/projects/{project['id']}/tasks", json={"title": "x"}).json()["id"]

    async def check():
        async with sessionmaker()() as session:
            task = await session.get(Task, task_id)
            admin = await session.scalar(select(User).where(User.username == "admin"))
            member = await session.get(User, mia["id"])
            system = Comment(task_id=task_id, author_kind="system", body="s")
            legacy = Comment(task_id=task_id, author_kind="user", author_name="Mia", body="old")
            session.add_all([system, legacy])
            await session.commit()
            assert await board.may_edit_comment(session, admin, task, system)
            assert not await board.may_edit_comment(session, member, task, system)
            # No stored author (imported, its author deleted): a name names no one, only an owner edits it.
            assert not await board.may_edit_comment(session, member, task, legacy)
            # One from before authors were stored got its author from the migration: the one member of its name.
            migration = importlib.import_module("plainboard.migrations.versions.fork_0020_comment_authors")
            await session.execute(migration.BACKFILL)
            await session.commit()
            await session.refresh(legacy)
            assert legacy.author_user_id == member.id and await board.may_edit_comment(session, member, task, legacy)
            edited = await board.edit_comment(session, task, system.id, "changed", by=admin)
            assert edited.body == "changed" and edited.edited_at is not None and edited.edited_by == "Admin"

    client.portal.call(check)


def test_an_answer_belongs_to_the_person_who_gave_it_not_to_a_namesake(client, project):
    """An answered request leaves a comment: it stores its author, so another member of the same name cannot edit it."""
    from sqlalchemy import select

    from plainboard.db import sessionmaker
    from plainboard.models import Task
    from plainboard.schemas import DecisionOption
    from plainboard.services import decisions as decision_service

    pid = project["id"]
    mia = new_user(client, "mia")
    assert client.put(f"/api/projects/{pid}/members/{mia['id']}", json={"role": "member"}).status_code == 200
    namesake = new_user(client, "mia2", name="Mia")
    assert client.put(f"/api/projects/{pid}/members/{namesake['id']}", json={"role": "member"}).status_code == 200
    task_id = client.post(f"/api/projects/{pid}/tasks", json={"title": "x"}).json()["id"]

    async def ask():
        async with sessionmaker()() as session:
            task = await session.get(Task, task_id)
            return (await decision_service.create(session, task, "Which?", options=[DecisionOption(label="A"), DecisionOption(label="B")])).id

    decision_id = client.portal.call(ask)
    sign_in(client, "mia", "mia-password")
    assert client.post(f"/api/decisions/{decision_id}/answer", json={"option_index": 0}).status_code == 200
    (comment,) = [c for c in client.get(f"/api/tasks/{task_id}").json()["comments"] if c["body"].startswith("**Decision:**")]
    assert comment["author_user_id"] == mia["id"]
    sign_in(client, "mia2", "mia2-password")
    assert client.patch(f"/api/tasks/{task_id}/comments/{comment['id']}", json={"body": "x"}).status_code == 403
