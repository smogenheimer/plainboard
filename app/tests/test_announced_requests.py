"""Announced requests (#18): an agent says ahead of time what it will need; it is not the user's turn yet."""

import json

from conftest import agents_by_slug, idle, wait_for
from test_orchestration import chat, conversation
from test_request_kinds import requests_of, ticket


def ask(client, pid: int, manager_id: int, args: dict) -> str:
    chat(client, manager_id, "TOOL request_decision " + json.dumps({"task_number": 1, **args}))
    wait_for(lambda: idle(client, pid))
    return [m["meta"]["result"] for m in conversation(client, manager_id)["messages"] if m["kind"] == "tool"][-1]


def row(client, pid: int, task_id: int) -> dict:
    return next(t for t in client.get(f"/api/projects/{pid}/tasks").json() if t["id"] == task_id)


def test_an_announced_request_waits_until_the_agent_asks_it(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    task = ticket(client, pid)

    result = ask(client, pid, manager["id"], {"kind": "review", "question": "Look at the menu once it is built", "announce": True})
    (announced,) = requests_of(client, task["id"])
    assert announced["status"] == "announced" and f"announced_id={announced['id']}" in result  # no evidence needed yet
    board = row(client, pid, task["id"])
    assert (board["open_decisions"], board["announced_requests"], board["waiting_on"]) == (0, 1, None)
    assert client.post(f"/api/decisions/{announced['id']}/answer", json={"option_index": 0}).status_code == 409

    chat(client, manager["id"], 'TOOL get_task {"number": 1}')
    wait_for(lambda: idle(client, pid))
    brief = [m["meta"]["result"] for m in conversation(client, manager["id"])["messages"] if m["kind"] == "tool"][-1]
    assert f"Review {announced['id']}: Look at the menu once it is built" in brief

    assert "is waiting" in ask(client, pid, manager["id"], {"kind": "review", "question": "Menu ok?", "details": "Open /preview/5173/", "announced_id": announced["id"]})
    (asked,) = requests_of(client, task["id"])
    assert (asked["id"], asked["status"], asked["question"]) == (announced["id"], "open", "Menu ok?")
    board = row(client, pid, task["id"])
    assert (board["open_decisions"], board["announced_requests"], board["waiting_on"]) == (1, 0, "you")


def test_only_an_announced_request_can_be_asked_and_it_can_be_withdrawn(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    task = ticket(client, pid)
    assert "No announced request 999" in ask(client, pid, manager["id"], {"question": "Colour?", "no_evidence_reason": "x", "announced_id": 999})
    ask(client, pid, manager["id"], {"kind": "action", "question": "Test it on a phone later", "announce": True})
    (announced,) = requests_of(client, task["id"])
    chat(client, manager["id"], f'TOOL resolve_decision {{"decision_id": {announced["id"]}, "withdraw": true}}')
    wait_for(lambda: idle(client, pid))
    assert [d["status"] for d in requests_of(client, task["id"])] == ["withdrawn"]
