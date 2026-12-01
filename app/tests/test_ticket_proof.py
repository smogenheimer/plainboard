"""Visual proof (#34) and test steps (#32) on a ticket: set by the user and the manager, read by every member."""

import json

from conftest import agents_by_slug, idle, wait_for
from test_flow import assignments, chat, delegate, make_member, manager_of, runner, tool_results


def user_turns(client, agent_id: int) -> str:
    messages = client.get(f"/api/agents/{agent_id}/conversation").json()["messages"]
    return "\n".join(m["content"] for m in messages if m["role"] == "user")


def test_the_user_sets_proof_and_test_steps_in_the_ticket(client, project):
    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Login", "needs_visual_proof": True, "test_steps": "- open /login"}).json()
    assert task["needs_visual_proof"] is True and task["test_steps"] == "- open /login"
    plain = client.post(f"/api/projects/{pid}/tasks", json={"title": "Other"}).json()
    assert plain["needs_visual_proof"] is False and plain["test_steps"] == ""
    updated = client.patch(f"/api/tasks/{task['id']}", json={"needs_visual_proof": False, "test_steps": "- open /login\n- sign in"}).json()
    assert updated["needs_visual_proof"] is False and updated["test_steps"] == "- open /login\n- sign in"
    assert client.get(f"/api/tasks/{task['id']}").json()["test_steps"] == "- open /login\n- sign in"


def test_only_the_manager_turns_on_proof_and_members_write_test_steps(client, project):
    pid = project["id"]
    make_member(client, pid)
    manager, dev = manager_of(client, pid), agents_by_slug(client, pid)["dev"]
    chat(client, manager["id"], 'TOOL create_tasks {"tickets": [{"title": "Proof", "needs_visual_proof": true, "test_steps": "- step one"}]}\n'
         'TOOL update_task {"number": 1, "test_steps": "- step two"}')  # fmt: skip
    wait_for(lambda: idle(client, pid))
    (task,) = client.get(f"/api/projects/{pid}/tasks").json()
    assert task["needs_visual_proof"] is True and task["test_steps"] == "- step two"

    chat(client, dev["id"], 'TOOL create_tasks {"tickets": [{"title": "Mine", "needs_visual_proof": true}]}\n'
         'TOOL update_task {"number": 1, "needs_visual_proof": false}\n'
         'TOOL set_test_steps {"number": 1, "test_steps": "- step three"}\nTOOL get_task {"number": 1}')  # fmt: skip
    wait_for(lambda: idle(client, pid))
    results = tool_results(client, dev["id"])
    assert results[0].startswith("Only the manager or the user turns on needs_visual_proof")
    assert results[1] == "Tool update_task is not available to you"
    assert results[2] == "Test steps of #1 saved."
    assert "Test steps:\n- step three" in results[3]
    assert "Needs visual proof: before and after picture missing" in results[3]
    tasks = client.get(f"/api/projects/{pid}/tasks").json()
    assert len(tasks) == 1 and tasks[0]["needs_visual_proof"] is True and tasks[0]["test_steps"] == "- step three"


def test_a_proof_ticket_tells_the_member_and_warns_at_hand_over_without_both_pictures(client, project):
    pid = project["id"]
    assert client.post(f"/api/projects/{pid}/repositories", json={"url": "https://gitlab.com/acme/api.git", "check_command": "./ci.sh"}).status_code == 201
    make_member(client, pid)
    manager, dev = manager_of(client, pid), agents_by_slug(client, pid)["dev"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Fix", "status": "in_progress", "needs_visual_proof": True, "test_steps": "- click Save"}).json()
    files = {"files": ("before-save.png", b"png", "image/png")}
    assert client.post(f"/api/tasks/{task['id']}/attachments", files=files).status_code == 201
    fake = runner(client)
    fake.branches["feat-a"] = "sha-a"
    hand_over = "TOOL merge_when_green " + json.dumps({"repository": "api", "branch": "feat-a"})
    chat(client, manager["id"], delegate("dev", "Fix it", hand_over, ticket_number=1))
    wait_for(lambda: idle(client, pid) and assignments(client, pid)[0]["status"] == "done")
    prompt = user_turns(client, dev["id"])
    assert "Test steps of ticket #1:\n- click Save" in prompt and "Ticket #1 needs visual proof" in prompt
    assert "Warning: ticket #1 needs visual proof and has no after picture" in tool_results(client, dev["id"])[0]

    files = {"files": ("after-save.png", b"png", "image/png")}
    assert client.post(f"/api/tasks/{task['id']}/attachments", files=files).status_code == 201
    fake.branches["feat-a"] = "sha-b"
    chat(client, manager["id"], delegate("dev", "Again", hand_over, ticket_number=1))
    wait_for(lambda: idle(client, pid) and all(a["status"] == "done" for a in assignments(client, pid)))
    assert "Warning" not in tool_results(client, dev["id"])[-1]
