"""A ticket's preferred member (#30): a wish for the manager, never a start by itself."""

import json

from conftest import idle, wait_for
from test_flow import assignments, delegate, make_member, manager_of, runner, tool_results
from test_orchestration import chat


def tool(name: str, **args) -> str:
    return f"TOOL {name} {json.dumps(args)}"


def test_the_user_names_a_preferred_member_and_deleting_the_member_clears_it(client, project):
    pid = project["id"]
    dev, qa = make_member(client, pid), make_member(client, pid, "QA")
    manager = manager_of(client, pid)
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Build it", "preferred_agent_id": dev["id"]}).json()
    assert task["preferred_agent_id"] == dev["id"]
    assert client.patch(f"/api/tasks/{task['id']}", json={"preferred_agent_id": qa["id"]}).json()["preferred_agent_id"] == qa["id"]
    # Only a member of this project's team, and not the manager, who hands the work out.
    assert client.patch(f"/api/tasks/{task['id']}", json={"preferred_agent_id": manager["id"]}).status_code == 400
    other = client.post("/api/projects", json={"name": "Other"}).json()
    stranger = make_member(client, other["id"], "Stranger")
    assert client.post(f"/api/projects/{pid}/tasks", json={"title": "x", "preferred_agent_id": stranger["id"]}).status_code == 400
    assert client.patch(f"/api/tasks/{task['id']}", json={"title": "Build it well"}).json()["preferred_agent_id"] == qa["id"]

    assert client.delete(f"/api/agents/{qa['id']}").status_code == 204
    assert client.get(f"/api/tasks/{task['id']}").json()["preferred_agent_id"] is None
    assert client.patch(f"/api/tasks/{task['id']}", json={"preferred_agent_id": dev["id"]}).json()["preferred_agent_id"] == dev["id"]
    assert client.patch(f"/api/tasks/{task['id']}", json={"preferred_agent_id": None}).json()["preferred_agent_id"] is None


def test_only_the_manager_names_it_and_the_member_prepares_the_waiting_ticket(client, project):
    pid = project["id"]
    dev = make_member(client, pid)
    manager = manager_of(client, pid)
    chat(client, manager["id"], tool("create_tasks", tickets=[{"title": "Build it", "preferred_agent": "dev"}, {"title": "Later"}]))
    wait_for(lambda: idle(client, pid))
    chat(client, manager["id"], tool("update_task", number=2, preferred_agent="Dev") + "\n" + tool("list_tasks") + "\n" + tool("update_task", number=2, preferred_agent=""))
    wait_for(lambda: idle(client, pid))
    results = tool_results(client, manager["id"])
    assert "(preferred: Dev)" in results[1] and "#1 [backlog] (medium) Build it (preferred: Dev)" in results[2]
    assert "preferred" not in results[3]
    assert [t["preferred_agent_id"] for t in sorted(client.get(f"/api/projects/{pid}/tasks").json(), key=lambda t: t["number"])] == [dev["id"], None]

    # The member reads and comments on the ticket while it waits, but names no preferred member and starts nothing.
    chat(client, dev["id"], tool("get_task", number=1) + "\n" + tool("add_comment", number=1, body="Needs the new API first") + "\n" + tool("create_tasks", tickets=[{"title": "Mine", "preferred_agent": "dev"}]))
    wait_for(lambda: idle(client, pid))
    text, commented, refused = tool_results(client, dev["id"])
    assert "Preferred member: Dev (a wish" in text and commented == "Commented on #1."
    assert "Only the manager names" in refused
    assert len(client.get(f"/api/projects/{pid}/tasks").json()) == 2 and assignments(client, pid) == []


def test_delegating_to_someone_else_is_said_once_and_the_manager_sees_the_wish(client, project):
    pid = project["id"]
    dev, qa = make_member(client, pid), make_member(client, pid, "QA")
    manager = manager_of(client, pid)
    client.post(f"/api/projects/{pid}/tasks", json={"title": "Build it", "status": "todo", "preferred_agent_id": dev["id"]})
    chat(client, manager["id"], "SAY ok")
    wait_for(lambda: idle(client, pid))
    assert "Preferred members of open tickets (a wish: delegate to them when the ticket starts, to someone else only if they are busy for long): #1 Dev." in runner(client).specs[-1].prompt

    chat(client, manager["id"], delegate("qa", "Do it", "SAY done", ticket_number=1))
    wait_for(lambda: idle(client, pid) and assignments(client, pid)[0]["status"] == "done")
    chat(client, manager["id"], delegate("qa", "Check it", "SAY checked", ticket_number=1))
    wait_for(lambda: idle(client, pid) and len(assignments(client, pid)) == 2 and assignments(client, pid)[1]["status"] == "done")
    first, second = [r for r in tool_results(client, manager["id"]) if r.startswith("Assignment #")]
    assert "Note: #1 names Dev as its preferred member" in first and "preferred" not in second
    assert [a["agent_id"] for a in assignments(client, pid)] == [qa["id"], qa["id"]]
