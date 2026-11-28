"""Who a ticket waits on (#19): derived from the database, never kept by hand."""

from plainboard.schemas import TaskOut
from plainboard.services.board import waiting_on


def ticket(**values) -> TaskOut:
    base = {"id": 1, "project_id": 1, "number": 1, "title": "t", "description": "", "status": "in_progress", "priority": "medium", "position": 0,
            "labels": [], "customer_title": "", "customer_description": "", "created_by_agent_id": None, "created_at": "2026-11-28T00:00:00", "updated_at": "2026-11-28T00:00:00"}
    return TaskOut.model_validate({**base, **values}, from_attributes=False)


def test_a_request_comes_first_then_work_then_a_pause_then_the_landing():
    assert waiting_on(ticket(open_decisions=1, active_agent_ids=[3]), "project_paused") == ("you", "")
    assert waiting_on(ticket(user_action="Test on a phone"), None) == ("you", "")
    assert waiting_on(ticket(manager_active=True), "project_paused") == ("agent", "")
    assert waiting_on(ticket(landing="checking"), "limit_paused") == ("paused", "limit_paused")
    assert waiting_on(ticket(landing="checking"), None) == ("check", "")
    assert waiting_on(ticket(landing="held"), None) == ("landing", "held")
    assert waiting_on(ticket(), None) == (None, "")
    assert waiting_on(ticket(status="done", open_decisions=1), None) == (None, "")
    assert waiting_on(ticket(status="backlog"), "project_paused") == (None, "")
    assert waiting_on(ticket(status="backlog", open_decisions=1), None) == ("you", "")
    assert waiting_on(ticket(status="backlog", user_action="Test on a phone"), None) == ("you", "")


def test_the_board_says_a_ticket_waits_on_a_pause_and_on_the_user(client, project):
    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Menu", "status": "todo"}).json()
    assert task["waiting_on"] is None
    assert client.post(f"/api/projects/{pid}/pause").status_code == 200
    (row,) = [t for t in client.get(f"/api/projects/{pid}/tasks").json() if t["id"] == task["id"]]
    assert (row["waiting_on"], row["waiting_reason"]) == ("paused", "project_paused")
    assert client.delete(f"/api/projects/{pid}/pause").status_code == 200
    assert client.get(f"/api/tasks/{task['id']}").json()["waiting_on"] is None
