"""One kind of request to the user (#17): decisions, reviews and actions in one place, the ticket's user action among them."""

import pytest
from conftest import agents_by_slug, idle, wait_for
from test_orchestration import chat, conversation, runner


def ticket(client, pid: int, title: str = "Phone build") -> dict:
    return client.post(f"/api/projects/{pid}/tasks", json={"title": title, "status": "review"}).json()


def requests_of(client, task_id: int) -> list[dict]:
    return client.get(f"/api/tasks/{task_id}").json()["decisions"]


def test_a_user_action_is_an_open_request_of_kind_action(client, project):
    pid = project["id"]
    task = ticket(client, pid)
    assert client.patch(f"/api/tasks/{task['id']}", json={"user_action": "Test it on a phone"}).status_code == 200
    (action,) = requests_of(client, task["id"])
    assert (action["kind"], action["question"], action["status"], action["options"]) == ("action", "Test it on a phone", "open", [])
    assert client.get(f"/api/tasks/{task['id']}").json()["user_action"] == "Test it on a phone"
    row = next(t for t in client.get(f"/api/projects/{pid}/tasks").json() if t["id"] == task["id"])
    assert (row["open_decisions"], row["open_kinds"]) == (1, ["action"])

    # The same text again changes nothing; another one replaces it; an empty one withdraws it.
    client.patch(f"/api/tasks/{task['id']}", json={"user_action": "Test it on a phone"})
    assert len(requests_of(client, task["id"])) == 1
    client.patch(f"/api/tasks/{task['id']}", json={"user_action": "Test it on a tablet"})
    assert [(d["question"], d["status"]) for d in requests_of(client, task["id"])] == [("Test it on a phone", "withdrawn"), ("Test it on a tablet", "open")]
    client.patch(f"/api/tasks/{task['id']}", json={"user_action": ""})
    assert all(d["status"] == "withdrawn" for d in requests_of(client, task["id"]))
    assert client.get(f"/api/tasks/{task['id']}").json()["user_action"] == ""


def test_an_action_is_done_through_the_requests_and_the_manager_hears_it(client, project):
    pid = project["id"]
    task = ticket(client, pid)
    client.patch(f"/api/tasks/{task['id']}", json={"user_action": "Test it on a phone"})
    (action,) = requests_of(client, task["id"])
    resp = client.post(f"/api/decisions/{action['id']}/answer", json={"text": ""})  # done needs no words
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "answered"
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["user_action"] == "" and detail["comments"][-1]["body"] == "Done: Test it on a phone"
    wait_for(lambda: idle(client, pid))
    assert 'finished "Test it on a phone" on ticket #1' in runner(client).specs[-1].prompt
    assert client.post(f"/api/decisions/{action['id']}/answer", json={"text": "again"}).status_code == 400


def test_the_manager_asks_for_a_review_or_an_action_with_its_kind(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    task = ticket(client, pid)
    chat(client, manager["id"], 'TOOL request_decision {"task_number": 1, "kind": "review", "question": "Does the new menu look right?", "details": "Open /preview/5173/"}')
    wait_for(lambda: idle(client, pid))
    (review,) = requests_of(client, task["id"])
    assert review["kind"] == "review" and [o["label"] for o in review["options"]] == ["Approve", "Request changes"]
    assert review["requested_by_agent_id"] == manager["id"]

    chat(client, manager["id"], 'TOOL request_decision {"task_number": 1, "kind": "action", "question": "Pick", "options": [{"label": "A"}]}')
    wait_for(lambda: idle(client, pid))
    results = [m["meta"]["result"] for m in conversation(client, manager["id"])["messages"] if m["kind"] == "tool"]
    assert "An action has no options" in results[-1]

    # The manager's own view names it a review, not a decision.
    chat(client, manager["id"], 'TOOL get_task {"number": 1}')
    wait_for(lambda: idle(client, pid))
    results = [m["meta"]["result"] for m in conversation(client, manager["id"])["messages"] if m["kind"] == "tool"]
    assert f"- Review {review['id']}: Does the new menu look right? (1. Approve; 2. Request changes)" in results[-1]


def test_a_ticket_with_an_open_action_is_not_unmarked_in_review(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    ticket(client, pid)
    chat(client, manager["id"], 'TOOL update_task {"number": 1, "status": "review", "user_action": "Play one round"}')
    wait_for(lambda: idle(client, pid))
    result = [m["meta"]["result"] for m in conversation(client, manager["id"])["messages"] if m["kind"] == "tool"][-1]
    assert "(user to do: Play one round)" in result and "Review is only for" not in result
    (action,) = requests_of(client, client.get(f"/api/projects/{pid}/tasks").json()[0]["id"])
    assert action["requested_by_agent_id"] == manager["id"]


def row(db, engine, table: str, **values) -> None:  # noqa: ANN001
    """A row as the tables were then: every required column without a default gets a plain value."""
    from datetime import datetime

    from sqlalchemy import inspect, text

    plain = {"INTEGER": 0, "BOOLEAN": False, "DATETIME": datetime(2026, 11, 1), "JSON": "[]", "FLOAT": 0.0}
    for column in inspect(engine).get_columns(table):
        if column["name"] not in values and not column["nullable"] and column.get("default") is None and not column.get("autoincrement") is True and column["name"] != "id":
            kind = str(column["type"]).split("(")[0].upper()
            values[column["name"]] = plain.get(kind, "")
    names = ", ".join(values)
    db.execute(text(f"INSERT INTO {table} ({names}) VALUES ({', '.join(':' + k for k in values)})"), values)


@pytest.mark.skipif(bool(__import__("os").environ.get("PLAINBOARD_DATABASE")), reason="the path from fork_0001 exists on SQLite only: PostgreSQL starts at today's tables")
def test_the_migration_turns_user_actions_into_open_actions_and_back(tmp_path, monkeypatch):
    from alembic import command
    from plainboard import config, migrate
    from sqlalchemy import create_engine, inspect, text

    monkeypatch.setenv("PLAINBOARD_DATA_DIR", str(tmp_path / "data"))
    config.get_config.cache_clear()
    (tmp_path / "data").mkdir()
    command.upgrade(migrate.alembic_config(), "fork_0001")
    engine = create_engine(config.get_config().sync_database_url)
    with engine.begin() as db:
        row(db, engine, "projects", id=1, name="P", slug="p")
        row(db, engine, "agents", id=7, project_id=1, name="Manager", slug="manager", is_manager=True)
        for number, action in ((1, "Test it on a phone"), (2, "")):
            row(db, engine, "tasks", id=number, project_id=1, number=number, title="T", status="review", user_action=action)
    command.upgrade(migrate.alembic_config(), "fork_0002")
    assert "user_action" not in {c["name"] for c in inspect(engine).get_columns("tasks")}
    with engine.begin() as db:
        rows = db.execute(text("SELECT task_id, kind, question, status, requested_by_agent_id FROM decisions")).all()
    assert [tuple(r) for r in rows] == [(1, "action", "Test it on a phone", "open", 7)]
    command.downgrade(migrate.alembic_config(), "fork_0001")
    with engine.begin() as db:
        assert db.execute(text("SELECT user_action FROM tasks WHERE id = 1")).scalar() == "Test it on a phone"
        assert db.execute(text("SELECT count(*) FROM decisions")).scalar() == 0
    command.upgrade(migrate.alembic_config(), "head")
    engine.dispose()
    config.get_config.cache_clear()


def test_a_decision_or_review_needs_evidence_or_a_reason_an_action_does_not(client, project):
    """#20: the user decides on what they can see: a file, a link, or the agent says why there is nothing."""
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    task = ticket(client, pid)

    def ask(args: dict) -> str:
        import json

        chat(client, manager["id"], "TOOL request_decision " + json.dumps({"task_number": 1, **args}))
        wait_for(lambda: idle(client, pid))
        return [m["meta"]["result"] for m in conversation(client, manager["id"])["messages"] if m["kind"] == "tool"][-1]

    assert "No evidence: attach what the user decides on" in ask({"kind": "review", "question": "Menu ok?"})
    assert "No evidence" in ask({"question": "Which colour?", "options": [{"label": "Red"}, {"label": "Blue"}]})
    assert requests_of(client, task["id"]) == []

    assert "is waiting" in ask({"kind": "review", "question": "Menu ok?", "details": "The pull request: https://github.com/o/r/pull/1"})
    assert "is waiting" in ask({"question": "Which colour?", "options": [{"label": "Red"}], "no_evidence_reason": "Nothing is built yet"})
    assert "is waiting" in ask({"kind": "action", "question": "Test it on a phone"})
    asked = {d["question"]: d for d in requests_of(client, task["id"])}
    assert asked["Which colour?"]["details"] == "_No evidence: Nothing is built yet_"
    assert set(asked) == {"Menu ok?", "Which colour?", "Test it on a phone"}
