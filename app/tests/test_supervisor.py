"""The supervisor (#27, #28): an agent in the hidden system project that reads every project, is held by no
pause and only proposes changes, which a press carries out."""

import json

from conftest import agents_by_slug, idle, runs_of, wait_for
from test_orchestration import runner


def _me(client) -> dict:
    out = client.get("/api/supervisor")
    assert out.status_code == 200, out.text
    return out.json()


def _say(client, *lines: str) -> dict:
    """A message to the supervisor; waits until its turn is over. Returns its run."""
    me = _me(client)
    sent = client.post("/api/supervisor/messages", json={"text": "\n".join(lines)})
    assert sent.status_code == 202, sent.text
    run_id = sent.json()["run_id"]
    assert run_id
    wait_for(lambda: idle(client, me["project_id"]))
    (run,) = [r for r in runs_of(client, me["project_id"]) if r["id"] == run_id]
    return run


def _tool(name: str, **args) -> str:
    return f"TOOL {name} {json.dumps(args)}"


def _answer(client) -> str:
    me = _me(client)
    messages = client.get(f"/api/agents/{me['agent_id']}/conversation").json()["messages"]
    return "\n".join(m["content"] for m in messages if m["role"] in ("assistant", "tool"))


def test_the_system_project_is_in_no_list(client, project):
    me = _me(client)
    assert me["project_id"] != project["id"]
    assert [p["id"] for p in client.get("/api/projects").json()] == [project["id"]]
    assert me["project_id"] not in {i.get("project_id") for i in client.get("/api/status").json()["issues"]}
    assert client.post(f"/api/projects/{me['project_id']}/export", json={}).status_code == 404
    assert client.delete(f"/api/projects/{me['project_id']}").status_code == 403
    assert _me(client)["agent_id"] == me["agent_id"]  # made once


def test_it_answers_while_everything_is_paused(client, project):
    me = _me(client)
    assert client.post("/api/pause").status_code == 200
    run = _say(client, _tool("overview"))
    assert run["status"] == "succeeded"
    assert "Demo Project" in runner(client).specs[-1].prompt or "Demo Project" in _answer(client)
    assert client.get(f"/api/projects/{me['project_id']}/agents").json()[0]["enabled"]
    assert client.get("/api/pause").json()["moving"] == []  # its turns are not "still moving"
    spec = runner(client).specs[-1]
    assert spec.toolset == "none"
    names = {t.name for t in spec.bridge.tools}
    assert "propose_ticket" in names and "create_task" not in names and "delegate" not in names


def test_it_reads_a_project_with_the_boards_tools(client, project):
    client.post(f"/api/projects/{project['id']}/tasks", json={"title": "Taxi meter rounds wrong"})
    _say(client, _tool("look", project="Demo", tool="list_tasks", args={}))
    assert "Taxi meter rounds wrong" in _answer(client)
    _say(client, _tool("look", project="Demo", tool="create_task", args={"title": "x"}))
    assert "Not a reading tool" in _answer(client)


def test_a_ticket_is_only_proposed_until_the_user_says_yes(client, project):
    pid = project["id"]
    run = _say(client, _tool("propose_ticket", project="Demo Project", title="Dark mode", description="The user wants it", priority="high"))
    (proposal,) = client.get("/api/supervisor/proposals", params={"open": True}).json()
    assert proposal["run_id"] == run["id"] and proposal["kind"] == "ticket" and "Dark mode" in proposal["summary"]
    assert client.get(f"/api/projects/{pid}/tasks").json() == []  # nothing written yet

    done = client.post(f"/api/supervisor/proposals/{proposal['id']}", json={"action": "yes"}).json()["proposal"]
    assert done["status"] == "done" and "#1" in done["result"]
    (task,) = client.get(f"/api/projects/{pid}/tasks").json()
    assert task["title"] == "Dark mode" and task["priority"] == "high"
    again = client.post(f"/api/supervisor/proposals/{proposal['id']}", json={"action": "yes"}).json()["proposal"]
    assert again["status"] == "done" and len(client.get(f"/api/projects/{pid}/tasks").json()) == 1  # once

    _say(client, "SAY ok")
    assert f"P{proposal['id']} (ticket): done" in runner(client).specs[-1].prompt  # it reads what became of it


def test_no_and_change(client, project):
    _say(client, _tool("propose_pause", project="Demo Project"))
    (first,) = client.get("/api/supervisor/proposals", params={"open": True}).json()
    assert client.post(f"/api/supervisor/proposals/{first['id']}", json={"action": "no"}).json()["proposal"]["status"] == "declined"
    assert client.get(f"/api/projects/{project['id']}").json().get("paused_at") is None

    _say(client, _tool("propose_ticket", project="Demo Project", title="Meter"))
    (second,) = client.get("/api/supervisor/proposals", params={"open": True}).json()
    out = client.post(f"/api/supervisor/proposals/{second['id']}", json={"action": "change", "text": "priority low"}).json()
    assert out["proposal"]["status"] == "declined" and out["sent"]["run_id"]
    me = _me(client)
    wait_for(lambda: idle(client, me["project_id"]))
    assert f"Change P{second['id']}: priority low" in runner(client).specs[-1].prompt


def test_an_answer_to_a_request(client, project):
    task = client.post(f"/api/projects/{project['id']}/tasks", json={"title": "Menu", "status": "review"}).json()
    client.patch(f"/api/tasks/{task['id']}", json={"user_action": "Test it on a phone"})
    (action,) = client.get(f"/api/tasks/{task['id']}").json()["decisions"]
    _say(client, _tool("open_requests"))
    assert f"R{action['id']}" in _answer(client)
    _say(client, _tool("propose_answer", id=action["id"], text="Works on my phone"))
    (proposal,) = client.get("/api/supervisor/proposals", params={"open": True}).json()
    assert client.post(f"/api/supervisor/proposals/{proposal['id']}", json={"action": "yes"}).json()["proposal"]["status"] == "done"
    (decision,) = client.get(f"/api/tasks/{task['id']}").json()["decisions"]
    assert decision["status"] == "answered"
    wait_for(lambda: idle(client, project["id"]))


def _review_with_evidence(client, project) -> tuple[dict, dict]:
    from plainboard.db import sessionmaker
    from plainboard.models import Task
    from plainboard.services import decisions

    task = client.post(f"/api/projects/{project['id']}/tasks", json={"title": "Menu", "status": "review"}).json()
    shot = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("menu.png", b"\x89PNG", "image/png")}).json()[0]

    async def make():
        async with sessionmaker()() as s:
            return (await decisions.create(s, await s.get(Task, task["id"]), "Menu ok?", kind="review", attachment_ids=[shot["id"]])).id

    assert client.portal.call(make)
    return task, shot


def test_an_answer_proposal_carries_the_evidence_it_was_shown(client, project):
    task, shot = _review_with_evidence(client, project)
    (action,) = client.get(f"/api/tasks/{task['id']}").json()["decisions"]
    _say(client, _tool("propose_answer", id=action["id"], option=0))
    (proposal,) = client.get("/api/supervisor/proposals", params={"open": True}).json()
    assert proposal["attachment_ids"] == [shot["id"]] and [a["id"] for a in proposal["attachments"]] == [shot["id"]]
    done = client.post(f"/api/supervisor/proposals/{proposal['id']}", json={"action": "yes", "attachment_ids": [shot["id"]]}).json()["proposal"]
    assert done["status"] == "done"
    (decision,) = client.get(f"/api/tasks/{task['id']}").json()["decisions"]
    assert (decision["status"], decision["attachment_ids"]) == ("answered", [shot["id"]])


def test_an_answer_proposal_with_changed_evidence_is_refused(client, project):
    task, shot = _review_with_evidence(client, project)
    (action,) = client.get(f"/api/tasks/{task['id']}").json()["decisions"]
    _say(client, _tool("propose_answer", id=action["id"], option=0))
    (proposal,) = client.get("/api/supervisor/proposals", params={"open": True}).json()
    client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("menu.png", b"\x89PNG newer", "image/png")})  # a newer version
    out = client.post(f"/api/supervisor/proposals/{proposal['id']}", json={"action": "yes", "attachment_ids": proposal["attachment_ids"]}).json()
    assert out["proposal"]["status"] == "failed" and "changed" in out["proposal"]["result"]
    (decision,) = client.get(f"/api/tasks/{task['id']}").json()["decisions"]
    assert decision["status"] == "open"


def test_without_room_it_answers_with_the_plain_status(client, project, monkeypatch):
    import time

    from plainboard.services import accounts

    async def used_up(session, agent, where=None):
        return int(time.time()) + 3600

    monkeypatch.setattr(accounts, "used_up_until", used_up)
    before = len(runner(client).specs)
    out = client.post("/api/supervisor/messages", json={"text": "why is nothing running?"}).json()
    assert out["run_id"] is None and "plain status" in out["plain"] and "Demo Project" in out["plain"]
    assert len(runner(client).specs) == before  # no model asked
    assert "plain status" in _answer(client)


def test_a_change_without_room_closes_the_proposal_unchanged(client, project, monkeypatch):
    import time

    from plainboard.services import accounts

    _say(client, _tool("propose_ticket", project="Demo Project", title="Meter"))
    (proposal,) = client.get("/api/supervisor/proposals", params={"open": True}).json()

    async def used_up(session, agent, where=None):
        return int(time.time()) + 3600

    monkeypatch.setattr(accounts, "used_up_until", used_up)
    out = client.post(f"/api/supervisor/proposals/{proposal['id']}", json={"action": "change", "text": "priority low"}).json()
    assert out["proposal"]["status"] == "declined" and out["sent"]["run_id"] is None
    assert "unchanged" in out["proposal"]["result"] and "Replaced" not in out["proposal"]["result"]


def test_start_fresh(client, project):
    _say(client, "SAY hello")
    _say(client, _tool("propose_ticket", project="Demo Project", title="Old"))
    assert client.post("/api/supervisor/new").status_code == 204
    assert client.get("/api/supervisor/proposals", params={"open": True}).json() == []
    _say(client, "SAY again")
    assert runner(client).specs[-1].resume_session_id is None


def test_only_admins(client, project):
    assert agents_by_slug(client, project["id"])  # the admin's client works; the rule is admin only
    from plainboard.services.access import RULES

    (rule,) = [r for r in RULES if r.path == "/api/supervisor"]
    assert rule.read == "admin"


def test_the_last_five_percent_is_kept_for_the_supervisor(client, project):
    from test_accounts import accounts
    from test_limit_pause import record
    from test_orchestration import chat

    client.patch(f"/api/accounts/{accounts(client)['Claude']['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})
    record(client, Claude=0.97)
    manager = agents_by_slug(client, project["id"])["manager"]
    chat(client, manager["id"], "SAY hello")
    wait_for(lambda: idle(client, project["id"]))
    (refused,) = [r for r in runs_of(client, project["id"]) if r["trigger"] == "chat"]
    assert refused["status"] == "failed" and "kept for the supervisor" in refused["error"]

    run = _say(client, "SAY still here")
    assert run["status"] == "succeeded"
    assert runner(client).specs[-1].credentials.claude_oauth_token == "tok-a"


def test_without_a_signed_in_subscription_it_answers_with_the_plain_status(client, project, monkeypatch):
    from plainboard.services import accounts

    async def none(*args, **kwargs):
        return None

    async def why(*args, **kwargs):
        return "'Claude' is not signed in"

    monkeypatch.setattr(accounts, "pick", none)
    monkeypatch.setattr(accounts, "not_signed_in", why)
    out = client.post("/api/supervisor/messages", json={"text": "status?"}).json()
    assert out["run_id"] is None and "cannot run ('Claude' is not signed in)" in out["plain"] and "Demo Project" in out["plain"]


def test_a_proposal_is_carried_out_once_even_when_pressed_twice_at_once(client, project):
    import asyncio

    from plainboard.db import sessionmaker
    from plainboard.services import supervisor

    _say(client, _tool("propose_ticket", project="Demo Project", title="Once"))
    (proposal,) = client.get("/api/supervisor/proposals", params={"open": True}).json()
    runs = client.app_ref.state.runs

    async def press():
        async with sessionmaker()() as s:
            row = await supervisor.get_proposal(s, proposal["id"])
            return (await supervisor.carry_out(s, runs, row, None)).status

    async def both():
        return await asyncio.gather(press(), press())

    assert "done" in client.portal.call(both)
    assert len(client.get(f"/api/projects/{project['id']}/tasks").json()) == 1


def test_an_imported_project_never_becomes_the_system_project():
    from plainboard.services.transfer import TABLES

    resets = {t.name: t.reset for t in TABLES}
    assert resets["projects"]["system"] is False and resets["agents"]["supervisor"] is False


def test_the_system_project_cannot_be_changed(client, project):
    me = _me(client)
    assert client.patch(f"/api/projects/{me['project_id']}", json={"limit_pause": True}).status_code == 403


def test_a_change_after_yes_sends_nothing_and_a_restart_settles_what_was_cut_off(client, project):
    from plainboard.db import sessionmaker
    from plainboard.models import Proposal
    from plainboard.services import supervisor

    _say(client, _tool("propose_ticket", project="Demo Project", title="Raced"))
    (proposal,) = client.get("/api/supervisor/proposals", params={"open": True}).json()
    assert client.post(f"/api/supervisor/proposals/{proposal['id']}", json={"action": "yes"}).json()["proposal"]["status"] == "done"
    out = client.post(f"/api/supervisor/proposals/{proposal['id']}", json={"action": "change", "text": "other title"}).json()
    assert out["proposal"]["status"] == "done" and out["sent"] is None

    async def cut_off() -> str:
        async with sessionmaker()() as s:
            row = await s.get(Proposal, proposal["id"])
            row.status = supervisor.WORKING
            await s.commit()
            await supervisor.recover(s)
            await s.refresh(row)
            return row.status + " " + row.result

    assert client.portal.call(cut_off).startswith("failed PlainBoard restarted")


def test_read_keys_do_not_reach_the_supervisor():
    from plainboard.services.access import READ_KEY_HIDDEN

    assert "/api/supervisor" in READ_KEY_HIDDEN


def test_reserve_refusal_leaves_the_members_updates_for_the_next_turn(client, project):
    from plainboard.db import sessionmaker
    from plainboard.orchestration import inbox
    from test_accounts import accounts
    from test_limit_pause import record
    from test_orchestration import chat, make_dev

    member = make_dev(client, project["id"])["id"]
    client.patch(f"/api/accounts/{accounts(client)['Claude']['id']}", json={"auth_mode": "oauth_token", "secret": "tok-a"})

    async def pending() -> int:
        async with sessionmaker()() as s:
            return await inbox.pending_count(s, member)

    async def send_update() -> None:
        async with sessionmaker()() as s:
            await inbox.push(s, member, "Please keep this inbox update")

    client.portal.call(send_update)
    record(client, Claude=0.97)
    chat(client, member, "SAY hello")
    wait_for(lambda: idle(client, project["id"]))
    (refused,) = [r for r in runs_of(client, project["id"]) if r["trigger"] == "chat"]
    assert refused["status"] == "failed" and "kept for the supervisor" in refused["error"]
    assert client.portal.call(pending) == 1

    record(client, Claude=0.50)
    chat(client, member, "SAY try again")
    wait_for(lambda: idle(client, project["id"]))
    assert "Please keep this inbox update" in runner(client).specs[-1].prompt
    assert client.portal.call(pending) == 0


def test_supervisor_creation_reloads_the_winner_after_a_rollback(client, monkeypatch):
    from plainboard.db import sessionmaker
    from plainboard.services import supervisor

    async def race() -> tuple[int, int]:
        async with sessionmaker()() as s:
            await supervisor.project(s)

        get_settings = supervisor.settings_service.get_all
        winner_id = None

        async def get_settings_during_race(session):
            nonlocal winner_id
            monkeypatch.setattr(supervisor.settings_service, "get_all", get_settings)
            async with sessionmaker()() as winner:
                winner_id = (await supervisor.agent(winner)).id
            return await get_settings(session)

        monkeypatch.setattr(supervisor.settings_service, "get_all", get_settings_during_race)
        async with sessionmaker()() as loser:
            found = await supervisor.agent(loser)
            assert winner_id is not None
            return found.id, winner_id

    found, winner = client.portal.call(race)
    assert found == winner


def test_pending_proposals_page_past_the_limit_separately_from_decisions(client):
    from plainboard.db import sessionmaker
    from plainboard.models import Proposal

    async def seed() -> None:
        async with sessionmaker()() as s:
            s.add(Proposal(kind="ticket", summary="Decided", status="done"))
            s.add_all(Proposal(kind="ticket", summary=f"Pending {i}") for i in range(201))
            s.add(Proposal(kind="ticket", summary="In progress", status="working"))
            await s.commit()

    client.portal.call(seed)

    def page(**params):
        response = client.get("/api/supervisor/proposals", params=params)
        assert response.status_code == 200
        return response.json()

    first = page(open=True, limit=200)
    assert len(first) == 200 and first[0]["summary"] == "Pending 200"
    (oldest,) = page(open=True, limit=200, before_id=first[-1]["id"])
    assert oldest["summary"] == "Pending 0"
    assert page(open=True, before_id=oldest["id"]) == []
    (decision,) = page(decided=True, limit=3)
    assert decision["summary"] == "Decided"


def test_it_shows_the_files_a_request_is_about(client, project):
    """Issue #51: the supervisor could only write. A decision about a picture was explained without the picture."""
    from plainboard.db import sessionmaker
    from plainboard.models import Task
    from plainboard.services import decisions

    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Menu", "status": "review"}).json()
    files = [("files", ("menu.png", b"\x89PNG one", "image/png")), ("files", ("notes.txt", b"words", "text/plain"))]
    picture, notes = client.post(f"/api/tasks/{task['id']}/attachments", files=files).json()

    async def make():
        async with sessionmaker()() as s:
            return (await decisions.create(s, await s.get(Task, task["id"]), "Menu ok?", kind="review", attachment_ids=[picture["id"]])).id

    request = client.portal.call(make)
    run = _say(client, _tool("get_request", id=request), _tool("show_files", attachment_ids=[picture["id"], notes["id"]]), _tool("show_files", attachment_ids=[99999]))
    assert run["status"] == "succeeded"
    me = _me(client)
    messages = client.get(f"/api/agents/{me['agent_id']}/conversation").json()["messages"]
    results = [m["meta"]["result"] for m in messages if m["kind"] == "tool" and "result" in m["meta"]]
    assert f"Files (show_files): {picture['id']} menu.png" in results[0]
    assert results[1] == "Shown: menu.png, notes.txt." and "Unknown attachment: 99999" in results[2]
    (shown,) = [m for m in messages if m["kind"] == "files"]
    assert [(f["id"], f["filename"]) for f in shown["meta"]["attachments"]] == [(picture["id"], "menu.png"), (notes["id"], "notes.txt")]
    assert client.get(f"/api/attachments/{picture['id']}").status_code == 200  # the admin's chat opens it where it is

    # The picture is replaced while the request is open: the request lists the current version, not the old one.
    (newer,) = client.post(f"/api/tasks/{task['id']}/attachments", files=[("files", ("menu.png", b"\x89PNG two", "image/png"))]).json()
    assert newer["id"] != picture["id"]
    _say(client, _tool("get_request", id=request))
    messages = client.get(f"/api/agents/{me['agent_id']}/conversation").json()["messages"]
    listed = [m["meta"]["result"] for m in messages if m["kind"] == "tool" and "result" in m["meta"]][-1]
    assert f"Files (show_files): {newer['id']} menu.png" in listed
