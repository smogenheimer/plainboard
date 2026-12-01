"""Custom board columns inside the five statuses (#26), and the manager's proposals of column changes."""

import pytest
from conftest import agents_by_slug, idle, wait_for
from test_orchestration import chat
from test_users import as_admin, new_user, sign_in


def column(client, pid: int, status: str, name: str) -> dict:
    resp = client.post(f"/api/projects/{pid}/columns", json={"status": status, "name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()


def task_row(client, task_id: int) -> dict:
    return client.get(f"/api/tasks/{task_id}").json()


def test_a_ticket_sits_in_a_column_of_its_status_and_leaves_it_with_a_status_change(client, project):
    pid = project["id"]
    testing = column(client, pid, "in_progress", "Testing")
    backlog_col = column(client, pid, "backlog", "Later")
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Build it", "status": "in_progress"}).json()
    assert task["column_id"] is None

    # Only a column of its own status, or of the status it moves to in the same change.
    assert client.patch(f"/api/tasks/{task['id']}", json={"column_id": backlog_col["id"]}).status_code == 400
    assert client.patch(f"/api/tasks/{task['id']}", json={"column_id": testing["id"]}).json()["column_id"] == testing["id"]
    assert client.patch(f"/api/tasks/{task['id']}", json={"title": "Build it well"}).json()["column_id"] == testing["id"]

    # A status change (by anyone) puts it into the plain part of its new status.
    moved = client.patch(f"/api/tasks/{task['id']}", json={"status": "review"}).json()
    assert (moved["status"], moved["column_id"]) == ("review", None)
    both = client.patch(f"/api/tasks/{task['id']}", json={"status": "backlog", "column_id": backlog_col["id"]}).json()
    assert (both["status"], both["column_id"]) == ("backlog", backlog_col["id"])

    # Renaming and reordering keep the tickets; deleting puts them back into the plain part.
    second = column(client, pid, "backlog", "Someday")
    assert client.patch(f"/api/projects/{pid}/columns/{backlog_col['id']}", json={"name": "Next up"}).json()["name"] == "Next up"
    order = client.put(f"/api/projects/{pid}/columns/order", json={"status": "backlog", "ids": [second["id"], backlog_col["id"]]})
    assert [c["name"] for c in order.json() if c["status"] == "backlog"] == ["Someday", "Next up"]
    assert task_row(client, task["id"])["column_id"] == backlog_col["id"]
    assert client.put(f"/api/projects/{pid}/columns/order", json={"status": "backlog", "ids": [second["id"]]}).status_code == 400
    assert client.post(f"/api/projects/{pid}/columns", json={"status": "todo", "name": "next UP"}).status_code == 409
    assert client.delete(f"/api/projects/{pid}/columns/{backlog_col['id']}").status_code == 204
    assert task_row(client, task["id"])["column_id"] is None
    assert [c["name"] for c in client.get(f"/api/projects/{pid}/columns").json()] == ["Someday", "Testing"]


def test_a_name_two_requests_take_at_once_is_refused_by_the_database(client, project, monkeypatch):
    """The service's check reads before it writes: two requests at once both pass it, the unique index stops the second."""
    from plainboard.services import columns

    pid = project["id"]
    other = column(client, pid, "todo", "Other")
    column(client, pid, "todo", "Testing")

    async def free(*_args, **_kwargs):  # what the second request saw before the first committed
        return None

    monkeypatch.setattr(columns, "_check_free", free)
    taken = client.post(f"/api/projects/{pid}/columns", json={"status": "in_progress", "name": "testing"})
    assert taken.status_code == 409 and "already" in taken.text
    assert client.patch(f"/api/projects/{pid}/columns/{other['id']}", json={"name": "TESTING"}).status_code == 409
    # Beyond ASCII too, also on SQLite, whose lower() leaves "Ä" as it is.
    column(client, pid, "todo", "Ärger")
    assert client.post(f"/api/projects/{pid}/columns", json={"status": "done", "name": "ärger"}).status_code == 409
    assert [c["name"] for c in client.get(f"/api/projects/{pid}/columns").json()] == ["Other", "Testing", "Ärger"]


def test_owners_change_columns_and_members_move_tickets_into_them(client, project):
    pid = project["id"]
    testing = column(client, pid, "todo", "Ready")
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Build it", "status": "todo"}).json()
    member, viewer = new_user(client, "max"), new_user(client, "vera")
    client.put(f"/api/projects/{pid}/members/{member['id']}", json={"role": "member"})
    client.put(f"/api/projects/{pid}/members/{viewer['id']}", json={"role": "viewer"})

    sign_in(client, "max", "max-password")
    assert client.get(f"/api/projects/{pid}/columns").status_code == 200
    assert client.post(f"/api/projects/{pid}/columns", json={"status": "todo", "name": "Mine"}).status_code == 403
    assert client.patch(f"/api/projects/{pid}/columns/{testing['id']}", json={"name": "x"}).status_code == 403
    assert client.delete(f"/api/projects/{pid}/columns/{testing['id']}").status_code == 403
    assert client.put(f"/api/projects/{pid}/columns/order", json={"status": "todo", "ids": [testing["id"]]}).status_code == 403
    assert client.patch(f"/api/tasks/{task['id']}", json={"column_id": testing["id"]}).status_code == 200

    sign_in(client, "vera", "vera-password")
    assert client.get(f"/api/projects/{pid}/columns").status_code == 200
    assert client.patch(f"/api/tasks/{task['id']}", json={"column_id": None}).status_code == 403
    as_admin(client)


def test_the_manager_proposes_columns_and_only_the_users_apply_changes_them(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    old = column(client, pid, "review", "Old")
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Board structure", "status": "review"}).json()
    client.patch(f"/api/tasks/{task['id']}", json={"column_id": old["id"]})
    changes = [
        {"action": "add", "name": "Testing", "status": "in_progress", "reason": "tickets wait for the tester"},
        {"action": "remove", "name": "Old"},
    ]
    chat(client, manager["id"], "TOOL propose_board_columns " + __import__("json").dumps({"task_number": 1, "changes": changes, "reason": "Make testing visible"}))
    wait_for(lambda: idle(client, pid))
    (proposal,) = [d for d in task_row(client, task["id"])["decisions"] if d["status"] == "open"]
    assert [o["label"] for o in proposal["options"]] == ["Apply", "Decline"] and 'Add "Testing" under In Progress' in proposal["details"]
    assert [c["name"] for c in client.get(f"/api/projects/{pid}/columns").json()] == ["Old"]  # nothing changed yet

    # The manager cannot accept it for the user.
    chat(client, manager["id"], f'TOOL resolve_decision {{"decision_id": {proposal["id"]}, "option": 1}}')
    wait_for(lambda: idle(client, pid))
    assert [c["name"] for c in client.get(f"/api/projects/{pid}/columns").json()] == ["Old"]

    answered = client.post(f"/api/decisions/{proposal['id']}/answer", json={"option_index": 0})
    assert answered.status_code == 200, answered.text
    assert [(c["status"], c["name"]) for c in client.get(f"/api/projects/{pid}/columns").json()] == [("in_progress", "Testing")]
    assert task_row(client, task["id"])["column_id"] is None

    # Declined: nothing changes.
    chat(client, manager["id"], 'TOOL propose_board_columns {"task_number": 1, "changes": [{"action": "rename", "name": "Testing", "new_name": "QA"}], "reason": "Shorter"}')
    wait_for(lambda: idle(client, pid))
    (second,) = [d for d in task_row(client, task["id"])["decisions"] if d["status"] == "open"]
    assert client.post(f"/api/decisions/{second['id']}/answer", json={"option_index": 1}).status_code == 200
    assert [c["name"] for c in client.get(f"/api/projects/{pid}/columns").json()] == ["Testing"]


def test_agents_see_and_set_a_tickets_column_by_name(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    column(client, pid, "in_progress", "Testing")
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Build it", "status": "in_progress"}).json()
    chat(client, manager["id"], 'TOOL update_task {"number": 1, "column": "testing"}')
    wait_for(lambda: idle(client, pid))
    testing = client.get(f"/api/projects/{pid}/columns").json()[0]
    assert task_row(client, task["id"])["column_id"] == testing["id"]
    chat(client, manager["id"], "TOOL get_board_summary {}")
    wait_for(lambda: idle(client, pid))
    messages = client.get(f"/api/agents/{manager['id']}/conversation").json()["messages"]
    assert any("#1 [in_progress/Testing]" in (m["content"] or "") for m in messages)


def test_the_migration_numbers_names_that_are_there_twice():
    import importlib

    from sqlalchemy import create_engine, text

    migration = importlib.import_module("plainboard.migrations.versions.fork_0021_unique_column_names")
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE board_columns (id INTEGER PRIMARY KEY, project_id INTEGER, name VARCHAR(60))"))
        rows = [(1, 1, "Testing"), (2, 1, "testing"), (3, 1, "Testing 2"), (4, 2, "Testing"), (5, 1, "TESTING")]
        conn.execute(text("INSERT INTO board_columns VALUES (:id, :p, :name)"), [{"id": i, "p": p, "name": n} for i, p, n in rows])
        migration.number_duplicates(conn)
        assert conn.execute(text("SELECT name FROM board_columns ORDER BY id")).scalars().all() == ["Testing", "testing 3", "Testing 2", "Testing", "TESTING 4"]


def test_the_migration_keys_names_by_casefold_and_numbers_the_ones_that_are_the_same():
    import importlib

    from sqlalchemy import create_engine, text

    migration = importlib.import_module("plainboard.migrations.versions.fork_0022_column_name_key")
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE board_columns (id INTEGER PRIMARY KEY, project_id INTEGER, name VARCHAR(60), name_key VARCHAR(240))"))
        rows = [(1, 1, "Ärger"), (2, 1, "ärger"), (3, 2, "ärger"), (4, 1, "Done")]
        conn.execute(text("INSERT INTO board_columns (id, project_id, name) VALUES (:id, :p, :name)"), [{"id": i, "p": p, "name": n} for i, p, n in rows])
        migration.fill_keys(conn)
        assert conn.execute(text("SELECT name, name_key FROM board_columns ORDER BY id")).all() == [
            ("Ärger", "ärger"), ("ärger 2", "ärger 2"), ("ärger", "ärger"), ("Done", "done"),
        ]


@pytest.mark.skipif(bool(__import__("os").environ.get("PLAINBOARD_DATABASE")), reason="the path from fork_0020 exists on SQLite only: PostgreSQL starts at today's tables")
def test_the_name_key_migration_goes_back_with_the_old_index(tmp_path, monkeypatch):
    from alembic import command
    from plainboard import config, migrate
    from sqlalchemy import create_engine, inspect

    monkeypatch.setenv("PLAINBOARD_DATA_DIR", str(tmp_path / "data"))
    config.get_config.cache_clear()
    (tmp_path / "data").mkdir()
    command.upgrade(migrate.alembic_config(), "fork_0022")
    engine = create_engine(config.get_config().sync_database_url)
    command.downgrade(migrate.alembic_config(), "fork_0021")
    with engine.connect() as conn:  # an expression index, which SQLAlchemy's reflection leaves out
        assert conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'uq_board_columns_project_name'").scalar() == 1
    assert "name_key" not in {c["name"] for c in inspect(engine).get_columns("board_columns")}
    command.downgrade(migrate.alembic_config(), "fork_0020")
    command.upgrade(migrate.alembic_config(), "head")
    engine.dispose()
    config.get_config.cache_clear()


def test_going_back_numbers_names_the_databases_lower_makes_the_same():
    import importlib

    from sqlalchemy import create_engine, text

    migration = importlib.import_module("plainboard.migrations.versions.fork_0022_column_name_key")
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE board_columns (id INTEGER PRIMARY KEY, project_id INTEGER, name VARCHAR(60))"))
        rows = [(1, 1, "Ärger"), (2, 1, "ärger"), (3, 1, "Done"), (4, 1, "DONE")]  # SQLite's lower() folds only ASCII
        conn.execute(text("INSERT INTO board_columns VALUES (:id, :p, :name)"), [{"id": i, "p": p, "name": n} for i, p, n in rows])
        migration.number_for_lower(conn)
        assert conn.execute(text("SELECT name FROM board_columns ORDER BY id")).scalars().all() == ["Ärger", "ärger", "Done", "DONE 2"]


def test_owners_rename_the_five_statuses_and_agents_see_both_names(client, project):
    """#51: the board's names of the statuses; the statuses themselves stay what agents work with."""
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    testing = column(client, pid, "in_progress", "Testing")
    renamed = client.put(f"/api/projects/{pid}/columns/statuses/in_progress", json={"name": " Doing ", "plain_name": "Waiting"})
    assert renamed.status_code == 200, renamed.text
    assert {"status": "in_progress", "name": "Doing", "plain_name": "Waiting"} in renamed.json()
    client.put(f"/api/projects/{pid}/columns/statuses/review", json={"name": "QA"})
    client.put(f"/api/projects/{pid}/columns/statuses/review", json={"name": ""})  # back to the built-in name
    names = client.get(f"/api/projects/{pid}/columns/statuses").json()
    assert [n["status"] for n in names] == ["backlog", "todo", "in_progress", "review", "done"]
    assert names[3] == {"status": "review", "name": "", "plain_name": ""}
    assert client.put(f"/api/projects/{pid}/columns/statuses/nope", json={"name": "x"}).status_code == 422

    # Agents read "<status> "<name>"/<column>" and still set the status by its value.
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Build it", "status": "in_progress"}).json()
    client.patch(f"/api/tasks/{task['id']}", json={"column_id": testing["id"]})
    for call in ("TOOL get_board_summary {}", 'TOOL list_tasks {}', 'TOOL get_task {"number": 1}', 'TOOL update_task {"number": 1, "priority": "high"}'):
        chat(client, manager["id"], call)
        wait_for(lambda: idle(client, pid))
    texts = [m["content"] or "" for m in client.get(f"/api/agents/{manager['id']}/conversation").json()["messages"]]
    assert sum('#1 [in_progress "Doing"/Testing]' in t for t in texts) >= 3
    assert any('in_progress "Doing": 1' in t for t in texts)
    assert any('Status: in_progress "Doing" (column: Testing)' in t for t in texts)

    # The ticket picker's "In Progress · Testing" is one change of status and column.
    client.patch(f"/api/tasks/{task['id']}", json={"status": "todo"})
    both = client.patch(f"/api/tasks/{task['id']}", json={"status": "in_progress", "column_id": testing["id"]}).json()
    assert (both["status"], both["column_id"]) == ("in_progress", testing["id"])


def test_only_owners_rename_statuses_and_the_manager_proposes_it(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    task_id = client.post(f"/api/projects/{pid}/tasks", json={"title": "Board names"}).json()["id"]
    chat(client, manager["id"], 'TOOL propose_board_columns {"task_number": 1, "changes": [{"action": "rename_status", "status": "review", "new_name": "QA"}], "reason": "Team says QA"}')
    wait_for(lambda: idle(client, pid))
    (proposal,) = [d for d in task_row(client, task_id)["decisions"] if d["status"] == "open"]
    assert 'Show the status "Review" as "QA"' in proposal["details"]
    assert client.get(f"/api/projects/{pid}/columns/statuses").json()[3]["name"] == ""
    assert client.post(f"/api/decisions/{proposal['id']}/answer", json={"option_index": 0}).status_code == 200
    assert client.get(f"/api/projects/{pid}/columns/statuses").json()[3]["name"] == "QA"

    member = new_user(client, "max")
    client.put(f"/api/projects/{pid}/members/{member['id']}", json={"role": "member"})
    sign_in(client, "max", "max-password")
    assert client.get(f"/api/projects/{pid}/columns/statuses").status_code == 200
    assert client.put(f"/api/projects/{pid}/columns/statuses/todo", json={"name": "Ready"}).status_code == 403
    as_admin(client)
