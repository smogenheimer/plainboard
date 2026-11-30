"""Epics (#47): a larger goal that holds tickets, with progress, and the manager told when its last ticket is done."""

import json

import pytest
from conftest import idle, wait_for
from sqlalchemy import select
from test_flow import make_member, manager_of, tool_results
from test_mcp_server import db
from test_orchestration import chat
from test_users import as_admin, new_user, sign_in


def tool(name: str, **args) -> str:
    return f"TOOL {name} {json.dumps(args)}"


def epics(client, pid: int) -> list[dict]:
    return client.get(f"/api/projects/{pid}/epics").json()


def told(client, manager_id: int) -> list[str]:
    from plainboard.models import InboxItem

    async def texts(s):
        return list(await s.scalars(select(InboxItem.text).where(InboxItem.agent_id == manager_id)))

    return [t for t in db(texts) if t.startswith("Epic ")]


def test_an_epic_holds_tickets_and_counts_archived_done_ones_as_done(client, project):
    pid = project["id"]
    resp = client.post(f"/api/projects/{pid}/epics", json={"title": "Checkout", "description": "Pay **fast**"})
    assert resp.status_code == 201, resp.text
    epic = resp.json()
    assert (epic["ref"], epic["status"], epic["done"], epic["total"]) == ("E1", "open", 0, 0)
    a = client.post(f"/api/projects/{pid}/tasks", json={"title": "Cart", "epic_id": epic["id"]}).json()
    b = client.post(f"/api/projects/{pid}/tasks", json={"title": "Pay"}).json()
    assert a["epic_id"] == epic["id"] and b["epic_id"] is None
    assert client.patch(f"/api/tasks/{b['id']}", json={"epic_id": epic["id"]}).json()["epic_id"] == epic["id"]
    other = client.post("/api/projects", json={"name": "Other"}).json()
    foreign = client.post(f"/api/projects/{other['id']}/epics", json={"title": "Elsewhere"}).json()
    assert foreign["ref"] == "E1"
    assert client.patch(f"/api/tasks/{b['id']}", json={"epic_id": foreign["id"]}).status_code == 404

    client.patch(f"/api/tasks/{a['id']}", json={"status": "done", "archived": True})
    (row,) = epics(client, pid)
    assert (row["done"], row["total"]) == (1, 2)
    # A ticket taken off the board without being done no longer counts.
    c = client.post(f"/api/projects/{pid}/tasks", json={"title": "Later", "epic_id": epic["id"]}).json()
    client.patch(f"/api/tasks/{c['id']}", json={"archived": True})
    assert (epics(client, pid)[0]["done"], epics(client, pid)[0]["total"]) == (1, 2)

    done = client.patch(f"/api/projects/{pid}/epics/{epic['id']}", json={"title": "Checkout v2", "status": "done"}).json()
    assert (done["title"], done["status"]) == ("Checkout v2", "done")
    assert client.patch(f"/api/projects/{pid}/epics/{epic['id']}", json={"status": "closed"}).status_code == 422
    second = client.post(f"/api/projects/{pid}/epics", json={"title": "Search"}).json()
    assert [e["ref"] for e in epics(client, pid)] == ["E2", "E1"]  # open first

    # Deleting an epic leaves its tickets without one; a new epic gets a new number.
    assert client.delete(f"/api/projects/{pid}/epics/{epic['id']}").status_code == 204
    assert client.get(f"/api/tasks/{b['id']}").json()["epic_id"] is None
    assert client.patch(f"/api/tasks/{b['id']}", json={"epic_id": second["id"]}).json()["epic_id"] == second["id"]
    assert client.patch(f"/api/tasks/{b['id']}", json={"epic_id": None}).json()["epic_id"] is None
    assert client.post(f"/api/projects/{pid}/epics", json={"title": "Third"}).json()["ref"] == "E3"


def test_members_change_epics_and_viewers_only_read_them(client, project):
    pid = project["id"]
    epic = client.post(f"/api/projects/{pid}/epics", json={"title": "Checkout"}).json()
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Cart"}).json()
    member, viewer = new_user(client, "max"), new_user(client, "vera")
    client.put(f"/api/projects/{pid}/members/{member['id']}", json={"role": "member"})
    client.put(f"/api/projects/{pid}/members/{viewer['id']}", json={"role": "viewer"})

    sign_in(client, "max", "max-password")
    assert client.post(f"/api/projects/{pid}/epics", json={"title": "Mine"}).status_code == 201
    assert client.patch(f"/api/projects/{pid}/epics/{epic['id']}", json={"description": "x"}).status_code == 200
    assert client.patch(f"/api/tasks/{task['id']}", json={"epic_id": epic["id"]}).status_code == 200

    sign_in(client, "vera", "vera-password")
    assert [e["title"] for e in epics(client, pid)] == ["Mine", "Checkout"]
    assert client.post(f"/api/projects/{pid}/epics", json={"title": "No"}).status_code == 403
    assert client.patch(f"/api/projects/{pid}/epics/{epic['id']}", json={"status": "done"}).status_code == 403
    assert client.delete(f"/api/projects/{pid}/epics/{epic['id']}").status_code == 403
    assert client.patch(f"/api/tasks/{task['id']}", json={"epic_id": None}).status_code == 403
    as_admin(client)


def test_the_manager_runs_epics_and_is_told_once_when_the_last_ticket_is_done(client, project):
    pid = project["id"]
    manager = manager_of(client, pid)
    chat(
        client,
        manager["id"],
        "\n".join(
            [
                tool("create_epic", title="Checkout", description="Pay fast"),
                tool("create_tasks", tickets=[{"title": "Cart", "epic": "E1"}, {"title": "Pay", "epic": "checkout"}, {"title": "Other"}]),
                tool("list_tasks", epic="e1"),
                tool("get_board_summary"),
                tool("get_task", number=1),
                tool("update_task", number=3, epic="E1"),
                tool("update_tasks", numbers=[3], epic=""),
                tool("update_task", number=3, epic="E9"),
            ]
        ),
    )
    wait_for(lambda: idle(client, pid))
    created, _, listed, summary, detail, moved, cleared, missing = tool_results(client, manager["id"])
    assert created == "Created epic E1."
    assert "Cart <E1>" in listed and "Pay <E1>" in listed and "Other" not in listed
    assert "Open epics: E1 Checkout [open] 0/2 done" in summary
    assert "Epic: E1 Checkout [open] 0/2 done" in detail
    assert "Other <E1>" in moved and cleared == "Updated #3." and 'No epic "E9"' in missing

    tasks = {t["number"]: t for t in client.get(f"/api/projects/{pid}/tasks").json()}
    client.patch(f"/api/tasks/{tasks[1]['id']}", json={"status": "done"})
    assert told(client, manager["id"]) == []
    client.patch(f"/api/tasks/{tasks[2]['id']}", json={"status": "done"})
    (notice,) = told(client, manager["id"])
    assert notice.startswith("Epic E1 (Checkout): all 2 tickets are done, the last was #2.")
    client.patch(f"/api/tasks/{tasks[3]['id']}", json={"status": "done"})  # not in the epic
    assert len(told(client, manager["id"])) == 1
    assert epics(client, pid)[0]["status"] == "open"  # nothing closes it by itself

    chat(client, manager["id"], tool("update_epic", epic="E1", status="done"))
    wait_for(lambda: idle(client, pid))
    assert tool_results(client, manager["id"])[-1] == "Updated: E1 Checkout [done] 2/2 done"
    # A closed epic: no more notices.
    client.patch(f"/api/tasks/{tasks[2]['id']}", json={"status": "review"})
    client.patch(f"/api/tasks/{tasks[2]['id']}", json={"status": "done"})
    assert len(told(client, manager["id"])) == 1


def test_members_read_the_epic_but_do_not_change_it(client, project):
    pid = project["id"]
    dev = make_member(client, pid)
    epic = client.post(f"/api/projects/{pid}/epics", json={"title": "Checkout"}).json()
    client.post(f"/api/projects/{pid}/tasks", json={"title": "Cart", "epic_id": epic["id"]})
    chat(client, dev["id"], "\n".join([tool("get_task", number=1), tool("create_tasks", tickets=[{"title": "Mine", "epic": "E1"}]), tool("create_epic", title="Mine")]))
    wait_for(lambda: idle(client, pid))
    text, refused = tool_results(client, dev["id"])[:2]
    assert "Epic: E1 Checkout [open] 0/1 done" in text
    assert "Only the manager puts tickets into an epic" in refused
    assert [e["title"] for e in epics(client, pid)] == ["Checkout"]


@pytest.mark.skipif(bool(__import__("os").environ.get("PLAINBOARD_DATABASE")), reason="the path from fork_0017 is tested on SQLite; PostgreSQL starts at today's tables")
def test_the_migration_adds_epics_and_goes_back(tmp_path, monkeypatch):
    from alembic import command
    from plainboard import config, migrate
    from sqlalchemy import create_engine, inspect

    monkeypatch.setenv("PLAINBOARD_DATA_DIR", str(tmp_path / "data"))
    config.get_config.cache_clear()
    (tmp_path / "data").mkdir()
    command.upgrade(migrate.alembic_config(), "fork_0018")
    engine = create_engine(config.get_config().sync_database_url)
    assert "epic_id" in {c["name"] for c in inspect(engine).get_columns("tasks")} and "epics" in inspect(engine).get_table_names()
    command.downgrade(migrate.alembic_config(), "fork_0017")
    assert "epic_id" not in {c["name"] for c in inspect(engine).get_columns("tasks")} and "epics" not in inspect(engine).get_table_names()
    command.upgrade(migrate.alembic_config(), "head")
    engine.dispose()
    config.get_config.cache_clear()
