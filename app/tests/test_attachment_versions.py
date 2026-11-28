"""Attachment versions on a ticket (#21): a new file replaces the old one, the ticket shows what is current."""

import pytest
from conftest import agents_by_slug, idle, wait_for
from test_orchestration import chat, conversation


def upload(client, task_id: int, name: str, content: bytes = b"png") -> dict:
    resp = client.post(f"/api/tasks/{task_id}/attachments", files={"files": (name, content, "image/png")})
    assert resp.status_code == 201, resp.text
    return resp.json()[0]


def files_of(client, task_id: int) -> dict[str, list]:
    return {a["id"]: (a["filename"], a["version"], a["replaced_by"]) for a in client.get(f"/api/tasks/{task_id}").json()["attachments"]}


def call(client, fn):
    from plainboard.db import sessionmaker

    async def run():
        async with sessionmaker()() as session:
            return await fn(session)

    return client.portal.call(run)


def test_a_file_of_the_same_name_is_the_next_version(client, project):
    task = client.post(f"/api/projects/{project['id']}/tasks", json={"title": "Menu"}).json()
    first = upload(client, task["id"], "menu.png")
    other = upload(client, task["id"], "hud.png")
    second = upload(client, task["id"], "menu.png", b"png2")
    third = upload(client, task["id"], "menu.png", b"png3")
    assert files_of(client, task["id"]) == {
        first["id"]: ("menu.png", 1, second["id"]),
        other["id"]: ("hud.png", 1, None),
        second["id"]: ("menu.png", 2, third["id"]),
        third["id"]: ("menu.png", 3, None),
    }


def test_a_file_names_the_version_it_replaces_and_never_an_old_one(client, project):
    from plainboard.models import Task
    from plainboard.services import board
    from plainboard.services.errors import ServiceError

    task = client.post(f"/api/projects/{project['id']}/tasks", json={"title": "Menu"}).json()
    draft = upload(client, task["id"], "draft.png")

    async def replace(session, replaces):
        return (await board.add_attachment(session, await session.get(Task, task["id"]), "final.png", "image/png", b"x", replaces=replaces)).id

    final = call(client, lambda s: replace(s, draft["id"]))
    assert files_of(client, task["id"])[draft["id"]] == ("draft.png", 1, final)
    with pytest.raises(ServiceError, match=f"replace the current version {final}"):
        call(client, lambda s: replace(s, draft["id"]))


def test_a_request_shows_only_current_versions_and_the_agent_reads_which_is_which(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Menu"}).json()
    old = upload(client, task["id"], "menu.png")
    new = upload(client, task["id"], "menu.png", b"png2")
    chat(client, manager["id"], f'TOOL request_decision {{"task_number": 1, "kind": "review", "question": "Menu ok?", "attachment_ids": [{old["id"]}]}}')
    wait_for(lambda: idle(client, pid))
    results = [m["meta"]["result"] for m in conversation(client, manager["id"])["messages"] if m["kind"] == "tool"]
    assert f"Replaced by a newer version: {old['id']} (current: {new['id']})" in results[-1]
    assert client.get(f"/api/tasks/{task['id']}").json()["decisions"] == []

    chat(client, manager["id"], 'TOOL get_task {"number": 1}')
    wait_for(lambda: idle(client, pid))
    text = [m["meta"]["result"] for m in conversation(client, manager["id"])["messages"] if m["kind"] == "tool"][-1]
    assert f"(old version, replaced by {new['id']})" in text and f"(new version of {old['id']})" in text


@pytest.mark.skipif(bool(__import__("os").environ.get("PLAINBOARD_DATABASE")), reason="the path from fork_0002 exists on SQLite only: PostgreSQL starts at today's tables")
def test_the_migration_adds_versions_and_goes_back(tmp_path, monkeypatch):
    from alembic import command
    from plainboard import config, migrate
    from sqlalchemy import create_engine, inspect

    monkeypatch.setenv("PLAINBOARD_DATA_DIR", str(tmp_path / "data"))
    config.get_config.cache_clear()
    (tmp_path / "data").mkdir()
    command.upgrade(migrate.alembic_config(), "fork_0003")
    engine = create_engine(config.get_config().sync_database_url)
    assert "replaces_id" in {c["name"] for c in inspect(engine).get_columns("attachments")}
    command.downgrade(migrate.alembic_config(), "fork_0002")
    assert "replaces_id" not in {c["name"] for c in inspect(engine).get_columns("attachments")}
    command.upgrade(migrate.alembic_config(), "head")
    engine.dispose()
    config.get_config.cache_clear()
