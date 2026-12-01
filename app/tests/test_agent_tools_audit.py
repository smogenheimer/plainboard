"""Agent tools for recent features (#52): what the manager, members and the supervisor read of them."""

import json

from conftest import idle, wait_for
from test_flow import make_member, manager_of, tool_results
from test_limit_pause import record, two_subscriptions
from test_orchestration import chat
from test_plain_budget import budget
from test_supervisor import _answer, _say, _tool


def tool(name: str, **args) -> str:
    return f"TOOL {name} {json.dumps(args)}"


def test_the_manager_reads_usage_under_budget_review_gate_and_reviewer_areas(client, project):
    pid = project["id"]
    two_subscriptions(client)
    budget(client, "Claude", five_hour=0.6)
    record(client, resets_in=7200, Claude=0.42)
    reviewer = make_member(client, pid, "Sec")
    assert client.patch(f"/api/agents/{reviewer['id']}", json={"reviews": ["app/auth/**"], "reviews_risky": ["**/migrations/**"]}).status_code == 200
    repo = client.post(f"/api/projects/{pid}/repositories", json={"url": "https://gitlab.com/acme/api.git"}).json()
    assert client.patch(f"/api/repositories/{repo['id']}", json={"review_gate": True}).status_code == 200
    client.post(f"/api/projects/{pid}/tasks", json={"title": "Old", "status": "done"})
    manager = manager_of(client, pid)
    chat(client, manager["id"], "\n".join([tool("get_project"), tool("list_repositories"), tool("list_agents"), tool("sort_tickets", status="done", numbers=[1])]))
    wait_for(lambda: idle(client, pid))
    settings, repos, team, sorted_ = tool_results(client, manager["id"])
    assert "Usage now: Claude: five_hour 42% of budget 60%, resets in 2 h" in settings
    assert "waits for the user's review" in repos
    assert "reviews: app/auth/** (risky: **/migrations/**)" in team
    assert "Done sorts itself by finish date" in sorted_


def test_a_member_reads_the_epic_of_its_ticket(client, project):
    pid = project["id"]
    epic = client.post(f"/api/projects/{pid}/epics", json={"title": "Checkout", "description": "Pay fast"}).json()
    client.post(f"/api/projects/{pid}/tasks", json={"title": "Cart", "epic_id": epic["id"]})
    member = make_member(client, pid)
    chat(client, member["id"], tool("get_epic", epic="E1"))
    wait_for(lambda: idle(client, pid))
    (one,) = tool_results(client, member["id"])
    assert "Pay fast" in one and "Cart" in one


def test_the_supervisor_looks_at_epics(client, project):
    client.post(f"/api/projects/{project['id']}/epics", json={"title": "Checkout"})
    _say(client, _tool("look", project="Demo", tool="list_epics", args={}))
    assert "E1" in _answer(client) and "Checkout" in _answer(client)
