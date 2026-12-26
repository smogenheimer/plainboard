"""Optional decisions (#314): the team doesn't wait, and without an answer the manager decides."""

import json
from datetime import timedelta

import pytest
from test_flow import flow_events, make_member, manager_of, stand_tick
from test_orchestration import chat, conversation, idle, runner, wait_for

from plainboard.db import sessionmaker
from plainboard.models import Decision, utcnow

OPTIONS = [{"label": "Wait for the change"}, {"label": "Release now"}]


def ask(client, pid: int, *, status: str = "in_progress", **args) -> dict:
    """A ticket with a decision the manager asked for. Returns the ticket."""
    ticket = client.post(f"/api/projects/{pid}/tasks", json={"title": "Next beta", "status": status}).json()
    args = {"task_number": ticket["number"], "question": "Wait or release?", "options": OPTIONS, "no_evidence_reason": "A question of timing", **args}  # the fork asks for evidence (#20)
    chat(client, manager_of(client, pid)["id"], f"TOOL request_decision {json.dumps(args)}")
    wait_for(lambda: idle(client, pid))
    return client.get(f"/api/tasks/{ticket['id']}").json()


def ask_optional(client, pid: int, **args) -> dict:
    return ask(client, pid, optional=True, recommended=2, **args)


def tool(client, pid: int, name: str, **args) -> dict:
    manager = manager_of(client, pid)["id"]
    chat(client, manager, f"TOOL {name} {json.dumps(args)}")
    wait_for(lambda: idle(client, pid))
    return [m["meta"] for m in conversation(client, manager)["messages"] if m["kind"] == "tool"][-1]


def pass_limit(client, decision_id: int) -> None:
    async def change() -> None:
        async with sessionmaker()() as s:
            (await s.get(Decision, decision_id)).decide_by = utcnow() - timedelta(minutes=1)
            await s.commit()

    client.portal.call(change)


def told_to_decide(client, pid: int) -> int:
    return [e["kind"] for e in flow_events(client, pid)].count("manager.told_to_decide")


def test_the_limit_wakes_the_manager_once(client, project):
    pid = project["id"]
    ticket = ask_optional(client, pid, decide_in_minutes=60)
    decision = ticket["decisions"][0]
    assert decision["optional"] and decision["recommended_option"] == 1 and decision["decide_by"].endswith("Z")
    assert (ticket["open_decisions"], ticket["open_optional_decisions"], ticket["decide_by"]) == (1, 1, decision["decide_by"])
    text = tool(client, pid, "get_task", number=ticket["number"])["result"]
    assert "Waiting for the user" not in text and "(1. Wait for the change; 2. Release now; recommended: 2; limit in 60 min)" in text
    fake = runner(client)
    assert stand_tick(client) == 0

    # While the project is paused the limit passes without a turn; the wake-up comes when the pause ends.
    pass_limit(client, decision["id"])
    client.post(f"/api/projects/{pid}/pause")
    turns = len(fake.specs)
    assert stand_tick(client) == 0 and len(fake.specs) == turns
    client.delete(f"/api/projects/{pid}/pause")
    assert stand_tick(client) == 1
    wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 1)
    assert "their time limit has passed. Decide now" in fake.specs[-1].prompt and "Decision %d on #%d" % (decision["id"], ticket["number"]) in fake.specs[-1].prompt

    # A restart forgets what the watcher holds in memory: the limit is not told again.
    client.app_ref.state.standstill._told.clear()
    assert stand_tick(client) == 0 and told_to_decide(client, pid) == 1
    # The user can still answer until somebody has decided.
    assert client.post(f"/api/decisions/{decision['id']}/answer", json={"option_index": 0}).status_code == 200
    wait_for(lambda: idle(client, pid))
    detail = client.get(f"/api/tasks/{ticket['id']}").json()
    assert (detail["open_optional_decisions"], detail["decide_by"]) == (0, None)


def test_an_answer_before_the_limit_means_no_wake(client, project):
    pid = project["id"]
    decision = ask_optional(client, pid, decide_in_minutes=5)["decisions"][0]
    assert client.post(f"/api/decisions/{decision['id']}/answer", json={"option_index": 0}).status_code == 200
    wait_for(lambda: idle(client, pid))
    pass_limit(client, decision["id"])
    assert stand_tick(client) == 0 and told_to_decide(client, pid) == 0


def test_the_manager_decides_only_optional_ones_itself(client, project):
    pid = project["id"]
    normal, optional = ask(client, pid), ask_optional(client, pid)
    refused = tool(client, pid, "resolve_decision", decision_id=normal["decisions"][0]["id"], option=2, note="Nothing blocks it", decided_myself=True)
    assert refused["is_error"] and "only the user decides it" in refused["result"]
    assert client.get(f"/api/tasks/{normal['id']}").json()["open_decisions"] == 1

    decision_id = optional["decisions"][0]["id"]
    refused = tool(client, pid, "resolve_decision", decision_id=decision_id, option=2, decided_myself=True)
    assert refused["is_error"] and "why" in refused["result"]
    assert not tool(client, pid, "resolve_decision", decision_id=decision_id, option=2, note="Nothing blocks it", decided_myself=True).get("is_error")
    detail = client.get(f"/api/tasks/{optional['id']}").json()
    assert detail["decisions"][0]["answered_by"] == "manager" and detail["decisions"][0]["answer_option"] == 1
    assert detail["comments"][-1]["author_kind"] == "agent"
    assert "The manager decided for the user: Release now — Nothing blocks it" in detail["comments"][-1]["body"]
    assert client.post(f"/api/decisions/{decision_id}/answer", json={"option_index": 0}).status_code == 409


@pytest.mark.parametrize("args", [
    {"recommended": 1}, {"decide_in_minutes": 60}, {"optional": True}, {"optional": True, "recommended": 3}, {"optional": True, "recommended": 1, "decide_in_minutes": 1},
])  # fmt: skip
def test_recommendation_and_limit_belong_to_optional_decisions(client, project, args):
    assert ask(client, project["id"], **args)["decisions"] == []


def test_only_a_normal_decision_keeps_its_ticket_waiting(client, project):
    from plainboard.services import board as board_service

    pid = project["id"]
    ask(client, pid)
    optional = ask_optional(client, pid, decide_in_minutes=60)

    async def idle_tickets() -> list[int]:
        async with sessionmaker()() as s:
            return [t.number for t in await board_service.idle_in_progress(s, pid)]

    assert client.portal.call(idle_tickets) == [optional["number"]]


def test_without_a_limit_the_manager_decides_when_the_team_rests(client, project):
    pid = project["id"]
    fake = runner(client)
    decision = ask_optional(client, pid, status="review")["decisions"][0]
    turns = len(fake.specs)
    assert stand_tick(client) == 0  # the manager has only just asked
    # Also without ready work or an idle member: this project has neither.
    assert stand_tick(client, 20) == 1
    wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 1)
    assert "the team rests" in fake.specs[-1].prompt and f"Decision {decision['id']} on #" in fake.specs[-1].prompt

    # Left open, it costs no further turn, also not after the board had something else to tell in between.
    assert stand_tick(client, 200) == 0 and stand_tick(client, 2000) == 0
    make_member(client, pid, "Dev1")
    client.post(f"/api/projects/{pid}/tasks", json={"title": "Write the docs", "status": "todo"})
    wait_for(lambda: idle(client, pid))
    turns = len(fake.specs)
    assert stand_tick(client, 4000) == 1
    wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 1)
    assert stand_tick(client, 6000) == 0 and stand_tick(client, 9000) == 0
