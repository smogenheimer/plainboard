"""Linked projects (#293, services/issue_links.py): bugs passed on as issues, and what comes back."""

import json
import re
from itertools import count
from types import SimpleNamespace

import pytest
from conftest import idle, wait_for
from test_flow import manager_of, runner, tool_results
from test_issues import tick
from test_signals import inbox_of, manager_tool
from test_transfer import bring_in, export
from test_users import as_admin, new_user, sign_in


@pytest.fixture
def core(client, project) -> dict:
    """The project the other one (``project``) builds on; linked."""
    other = client.post("/api/projects", json={"name": "Core"}).json()
    resp = client.post(f"/api/projects/{project['id']}/issue-links", json={"project_id": other["id"]})
    assert resp.status_code == 201, resp.text
    return other


def tool(client, pid: int, name: str, **args) -> str:
    return manager_tool(client, pid, f"TOOL {name} {json.dumps(args)}")


def bug(client, pid: int, title: str = "Export crashes", **more) -> str:
    return tool(client, pid, "report_bug", **{"project": "Core", "title": title, "text": "Trace: boom", **more})


def reports(client, pid: int) -> list[dict]:
    return client.get(f"/api/projects/{pid}/issue-reports").json()["items"]


def issues(client, pid: int, which: str = "all") -> list[dict]:
    return client.get(f"/api/projects/{pid}/issues?filter={which}").json()["items"]


def state(client, pid: int) -> str:
    return reports(client, pid)[0]["state"]


def test_only_an_owner_of_both_projects_links_and_unlinks_them(client, project):
    pid = project["id"]
    other = client.post("/api/projects", json={"name": "Core"}).json()["id"]
    hidden = client.post("/api/projects", json={"name": "Hidden"}).json()["id"]
    olga = new_user(client, "olga")
    client.put(f"/api/projects/{pid}/members/{olga['id']}", json={"role": "owner"})
    client.put(f"/api/projects/{other}/members/{olga['id']}", json={"role": "member"})
    url = f"/api/projects/{pid}/issue-links"

    sign_in(client, "olga", "olga-password")
    assert client.get(url).json() == {"items": [], "candidates": []}
    assert client.post(url, json={"project_id": other}).status_code == 403
    assert client.post(url, json={"project_id": hidden}).status_code == 404  # not told apart from one that is not there
    assert client.post(url, json={"project_id": 9999}).status_code == 404
    as_admin(client)
    client.put(f"/api/projects/{other}/members/{olga['id']}", json={"role": "owner"})
    sign_in(client, "olga", "olga-password")
    assert [c["name"] for c in client.get(url).json()["candidates"]] == ["Core"]
    assert client.post(url, json={"project_id": pid}).status_code == 422
    assert client.post(url, json={"project_id": other}).status_code == 201
    assert client.post(url, json={"project_id": other}).status_code == 409
    assert client.post(f"/api/projects/{other}/issue-links", json={"project_id": pid}).status_code == 409  # one link, both ways
    (there,) = client.get(f"/api/projects/{other}/issue-links").json()["items"]
    assert (there["project_id"], there["can_change"], there["created_by"]) == (pid, True, "Olga")
    assert client.get(f"/api/projects/{pid}/issue-sources").json() == []  # not one to change or delete there
    assert client.delete(f"/api/projects/{other}/issue-sources/{there['source_id']}").status_code == 404

    as_admin(client)
    client.put(f"/api/projects/{other}/members/{olga['id']}", json={"role": "viewer"})
    sign_in(client, "olga", "olga-password")
    assert client.get(url).json()["items"][0]["can_change"] is False
    assert client.delete(f"{url}/{other}").status_code == 403
    as_admin(client)
    assert client.delete(f"{url}/{other}").status_code == 204
    assert client.get(f"/api/projects/{other}/issue-links").json()["items"] == []
    assert client.delete(f"{url}/{other}").status_code == 404


def test_a_bug_goes_over_and_its_state_comes_back_until_it_is_fixed(client, project, core):
    pid, cid = project["id"], core["id"]
    manager, fake = manager_of(client, pid), runner(client)
    waiting = client.post(f"/api/projects/{pid}/tasks", json={"title": "Ship the export"}).json()
    file = client.post(f"/api/tasks/{waiting['id']}/attachments", files={"files": ("trace.txt", b"boom", "text/plain")}).json()
    file = file[0]
    assert "as R" in bug(client, pid, ticket_number=waiting["number"], attachment_ids=[file["id"]])
    assert "Linked projects: Core" in fake.specs[-1].system_prompt

    (issue,) = issues(client, cid, "attention")
    assert (issue["source_kind"], issue["source_name"], issue["author"], issue["task_id"]) == ("project", project["name"], project["name"], None)
    detail = client.get(f"/api/projects/{cid}/issues/{issue['id']}").json()
    assert detail["attachments"][0]["filename"] == "trace.txt" and detail["attachments"][0]["id"] != file["id"]
    assert "Ship the export" not in json.dumps(detail) and f"#{waiting['number']}" not in detail["body"]
    assert client.get(f"/api/projects/{cid}/tasks").json() == []
    assert tick(client) == 1 and "Export crashes" in inbox_of(client, manager_of(client, cid)["id"])[-1]

    # Templates and assignees are for the outside: nothing of them here, and the manager answers without the switch.
    client.put(f"/api/projects/{cid}/issue-settings", json={"auto_reply": True, "set_assignee": True})
    assert "Reply sent" in tool(client, cid, "reply_issue", issue_id=issue["id"], text="Which version?")
    assert "no assignee" in tool(client, cid, "assign_issue", issue_id=issue["id"])
    turns = len(fake.specs)
    assert tick(client, 11) == 1
    note = inbox_of(client, manager["id"])[-1]
    assert "1 new answer" in note and f"blocks #{waiting['number']}" in note and "Which version" not in note
    wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 1)
    listed = tool(client, pid, "list_reports", ids=[reports(client, pid)[0]["id"]])
    assert "[Core" in listed and "Which version?" in listed
    assert "Sent to Core" in tool(client, pid, "comment_report", report_id=reports(client, pid)[0]["id"], text="Version 3")

    # Accepted and in progress show in the state and tell nobody.
    assert state(client, pid) == "open"
    task = client.post(f"/api/projects/{cid}/issues/{issue['id']}/ticket", json={}).json()
    assert "Version 3" in client.get(f"/api/tasks/{task['id']}").json()["description"]
    assert state(client, pid) == "accepted"
    client.patch(f"/api/tasks/{task['id']}", json={"status": "in_progress"})
    told = len(inbox_of(client, manager["id"]))
    tick(client, 30)
    assert state(client, pid) == "in_progress" and len(inbox_of(client, manager["id"])) == told

    client.patch(f"/api/tasks/{task['id']}", json={"status": "done"})
    tick(client, 60)
    assert state(client, pid) == "fixed" and issues(client, cid)[0]["state"] == "closed" and issues(client, cid)[0]["closed_as"] == "fixed"
    assert ": fixed" in inbox_of(client, manager["id"])[-1]
    assert "is fixed in Core" in client.get(f"/api/tasks/{waiting['id']}").json()["comments"][-1]["body"]
    client.patch(f"/api/tasks/{task['id']}", json={"status": "in_progress"})  # reopened there
    tick(client, 90)
    assert state(client, pid) == "in_progress" and issues(client, cid)[0]["state"] == "open"
    client.patch(f"/api/tasks/{task['id']}", json={"status": "done"})
    tick(client, 120)
    assert state(client, pid) == "fixed"

    # Not fixed, says the reporter: pending again, and the ticket lets go of it without moving.
    assert "open again" in tool(client, pid, "comment_report", report_id=reports(client, pid)[0]["id"], text="Still crashes", not_fixed=True)
    assert state(client, pid) == "open" and [i["id"] for i in issues(client, cid, "attention")] == [issue["id"]]
    full = client.get(f"/api/tasks/{task['id']}").json()
    assert full["status"] == "done" and full["issue"] is None and "not fixed" in full["comments"][-1]["body"]
    assert "say in the comment why" in tool(client, cid, "close_issue", issue_id=issue["id"], reason="not_planned").lower()
    tool(client, cid, "close_issue", issue_id=issue["id"], reason="not_planned", comment="Works as meant")
    tick(client, 150)
    assert state(client, pid) == "declined" and "closed without a fix" in inbox_of(client, manager["id"])[-1]

    from plainboard.models import IssueComment, IssueEvent
    from sqlalchemy import func, select
    from test_docs import db

    async def left(s):
        unsent = select(func.count(IssueComment.id)).where(IssueComment.outgoing, IssueComment.sent_at.is_(None))
        return await s.scalar(select(func.count(IssueEvent.id))), await s.scalar(unsent)

    assert db(client, left) == (0, 0)  # nothing in the outbox, no template reply
    answers = client.get(f"/api/projects/{pid}/issue-reports/{reports(client, pid)[0]['id']}").json()["comments"]
    assert [(c["own"], c["body"]) for c in answers] == [(False, "Which version?"), (True, "Version 3"), (True, "Still crashes"), (False, "Works as meant")]
    assert {c["author"] for c in answers if not c["own"]} == {"Core"}


def test_each_side_sees_only_its_own_part(client, project, core):
    pid, cid = project["id"], core["id"]
    bug(client, pid)
    (report,), (issue,) = reports(client, pid), issues(client, cid)
    # The managers: neither reaches the other's rows by id, nor files of another project.
    assert "not found" in tool(client, pid, "get_issue", ids=[issue["id"]])
    assert "not found" in tool(client, cid, "list_reports", ids=[report["id"]])
    assert "not found" in tool(client, cid, "comment_report", report_id=report["id"], text="x")
    task = client.post(f"/api/projects/{cid}/tasks", json={"title": "Secret plan"}).json()
    file = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("plan.txt", b"x", "text/plain")}).json()
    file = file[0]
    assert "Unknown attachment" in bug(client, pid, "Another one", attachment_ids=[file["id"]])
    assert len(reports(client, pid)) == 1
    uma = new_user(client, "uma")
    client.put(f"/api/projects/{pid}/members/{uma['id']}", json={"role": "member"})
    sign_in(client, "uma", "uma-password")
    assert client.get(f"/api/projects/{pid}/issue-reports/{report['id']}").json()["body"] == "Trace: boom"
    for url in (f"/projects/{cid}/issues", f"/projects/{cid}/issue-reports", f"/projects/{cid}/issue-links", f"/projects/{pid}/issues/{issue['id']}", f"/projects/{cid}/issue-reports/{report['id']}"):
        assert client.get(f"/api{url}").status_code == 404, url
    as_admin(client)
    assert client.get(f"/api/projects/{cid}/issue-reports/{report['id']}").status_code == 404
    assert client.post(f"/api/projects/{pid}/issues/{issue['id']}/close", json={}).status_code == 404


def test_the_same_bug_is_reported_once_and_open_reports_are_bounded(client, project, core, monkeypatch):
    from plainboard.services import issue_links

    pid = project["id"]
    bug(client, pid, "Export crashes on empty lists")
    number = reports(client, pid)[0]["number"]
    assert f"Reported already: {number}" in bug(client, pid, "export crashes, on empty lists!", force=True)
    assert f"Reported already: {number}" in bug(client, pid, "Export crashes on empty list")
    assert "Reported to Core" in bug(client, pid, "Export crashes on empty list", force=True)
    monkeypatch.setattr(issue_links, "MAX_OPEN", 2)
    assert "still open" in bug(client, pid, "Something else")
    assert len(issues(client, core["id"])) == 2


def test_the_owners_set_how_many_messages_go_over_a_link_in_a_day(client, project, core):
    pid, cid = project["id"], core["id"]
    here, there = f"/api/projects/{pid}/issue-links", f"/api/projects/{cid}/issue-links"

    def limits() -> list[int]:
        return [client.get(url).json()["items"][0]["daily_limit"] for url in (here, there)]

    def write(text: str) -> str:
        return tool(client, pid, "comment_report", report_id=reports(client, pid)[0]["id"], text=text)

    assert limits() == [50, 50]
    assert "49 of 50 messages to Core left in 24 hours." in (sent := bug(client, pid)) and "frees up" not in sent
    listed = tool(client, pid, "list_reports")
    assert "Core: 49 of 50 messages (reports, comments) left in 24 hours; 50 of 50 answers to its reports left in 24 hours; 1 of 25 reports open" in listed
    assert "What you may write to each in 24 hours is limited" in runner(client).specs[-1].system_prompt
    assert client.patch(f"{here}/{cid}", json={"daily_limit": 1}).json()["daily_limit"] == 1
    assert limits() == [1, 1]
    refused = write("more")
    assert "1 messages in 24 hours" in refused and "Linked projects" in refused and "owner of both projects" in refused
    assert re.search(r"next one is possible in (24 h|23 h)", refused)
    (issue,) = issues(client, cid)
    assert "Reply sent" in tool(client, cid, "reply_issue", issue_id=issue["id"], text="Which version?")  # counted for itself
    assert "0 of 1 answers to its reports left" in tool(client, cid, "list_reports")
    assert "1 messages in 24 hours" in tool(client, cid, "reply_issue", issue_id=issue["id"], text="And which system?")

    assert client.patch(f"{there}/{pid}", json={"daily_limit": 2}).status_code == 200  # from the other side, at once
    assert limits() == [2, 2]
    assert re.search(r"Sent to Core\. 0 of 2 messages to Core left in 24 hours\. Put the rest into one message\. The next one frees up in 2", write("Version 3"))
    assert "2 messages in 24 hours" in write("Version 4")
    assert client.patch(f"{here}/{cid}", json={"daily_limit": 0}).status_code == 200
    assert limits() == [0, 0]
    assert "left in 24 hours" not in (sent := write("Version 4")) and "Sent to Core." in sent
    assert "left in 24 hours" not in (sent := tool(client, cid, "reply_issue", issue_id=issue["id"], text="And which system?")) and "Reply sent" in sent
    assert "Core: no message limit; 1 of 25 reports open" in tool(client, pid, "list_reports")
    client.patch(f"{here}/{cid}", json={"daily_limit": 5})
    assert "with the comment. 2 of 5 answers to" in tool(client, cid, "close_issue", issue_id=issue["id"], comment="Fixed in 3.1")
    client.patch(f"{here}/{cid}", json={"daily_limit": 0})

    assert client.patch(f"{here}/{cid}", json={"daily_limit": -1}).status_code == 422
    olga = new_user(client, "olga")
    client.put(f"/api/projects/{pid}/members/{olga['id']}", json={"role": "owner"})
    client.put(f"/api/projects/{cid}/members/{olga['id']}", json={"role": "member"})
    sign_in(client, "olga", "olga-password")
    assert client.get(here).json()["items"][0]["can_change"] is False
    assert client.patch(f"{here}/{cid}", json={"daily_limit": 9}).status_code == 403
    assert client.patch(f"{there}/{pid}", json={"daily_limit": 9}).status_code == 403
    as_admin(client)
    assert limits() == [0, 0]
    assert client.delete(f"{here}/{cid}").status_code == 204
    assert client.patch(f"{here}/{cid}", json={"daily_limit": 9}).status_code == 404


def test_a_removed_link_keeps_everything_and_a_new_one_goes_on_with_it(client, project, core):
    pid, cid = project["id"], core["id"]
    bug(client, pid)
    (issue,) = issues(client, cid)
    task = client.post(f"/api/projects/{cid}/issues/{issue['id']}/ticket", json={}).json()
    assert client.delete(f"/api/projects/{cid}/issue-links/{pid}").status_code == 204
    (report,) = reports(client, pid)
    assert (report["linked"], report["state"], report["project_name"]) == (False, "accepted", "Core")
    assert issues(client, cid)[0]["link_gone"] and client.get(f"/api/tasks/{task['id']}").json()["issue"]["id"] == issue["id"]
    assert client.post(f"/api/projects/{cid}/issues/{issue['id']}/reply", json={"body": "x"}).status_code == 409
    assert "Not a linked project" in bug(client, pid, "New one")
    assert "### Linked projects\n(removed)" in runner(client).specs[-1].prompt
    client.patch(f"/api/tasks/{task['id']}", json={"status": "done"})
    tick(client, 60)
    assert state(client, pid) == "accepted" and issues(client, cid)[0]["state"] == "closed"  # nothing goes over

    client.patch(f"/api/projects/{cid}", json={"name": "Core 2"})
    assert reports(client, pid)[0]["project_name"] == "Core"
    assert client.post(f"/api/projects/{pid}/issue-links", json={"project_id": cid}).status_code == 201
    (report,) = reports(client, pid)
    assert (report["linked"], report["state"], report["project_name"]) == (True, "fixed", "Core 2")


def test_a_deleted_project_leaves_the_others_issues_and_reports(client, project, core):
    pid, cid = project["id"], core["id"]
    bug(client, pid)
    tool(client, cid, "report_bug", project=project["name"], title="Wrong call", text="You call it twice")
    copy = bring_in(client, export(client, pid)).json()["project"]["id"]
    assert client.get(f"/api/projects/{copy}/issue-links").json()["items"] == []
    assert [r["linked"] for r in reports(client, copy)] == [False] and [i["title"] for i in issues(client, copy)] == ["Wrong call"]

    assert client.delete(f"/api/projects/{cid}").status_code in (200, 204)
    (report,) = reports(client, pid)
    assert (report["title"], report["project_name"], report["linked"]) == ("Export crashes", "Core", False)
    (issue,) = issues(client, pid)
    assert issue["title"] == "Wrong call" and issue["source_name"] == "Core" and issue["link_gone"]
    assert client.post(f"/api/projects/{pid}/issues/{issue['id']}/ticket", json={}).status_code == 200
    tick(client, 60)


def test_a_person_declines_or_removes_and_a_deleted_ticket_lets_go(client, project, core):
    pid, cid = project["id"], core["id"]
    bug(client, pid)
    (issue,) = issues(client, cid)
    task = client.post(f"/api/projects/{cid}/issues/{issue['id']}/ticket", json={}).json()
    client.delete(f"/api/tasks/{task['id']}")
    tick(client, 60)
    assert state(client, pid) == "open" and len(issues(client, cid, "attention")) == 1
    url = f"/api/projects/{cid}/issues/{issue['id']}"
    assert client.post(f"{url}/close", json={"reason": "declined"}).status_code == 422
    assert client.post(f"{url}/close", json={"reason": "declined", "comment": "By design"}).status_code == 204
    assert state(client, pid) == "declined"
    bug(client, pid, "Second")
    second = next(i for i in issues(client, cid) if i["title"] == "Second")
    assert client.delete(f"/api/projects/{cid}/issues/{second['id']}").status_code == 204
    (gone,) = [r for r in reports(client, pid) if r["title"] == "Second"]
    assert gone["state"] == "declined" and not gone["linked"]


def long_text(size: int) -> str:
    return "".join(f"Line {n} of {size}.\n" for n in range(size))[: size - 4] + " END"


def read_all(client, pid: int, monkeypatch, name: str, ident: int, start: str) -> str:
    """The comment beginning with ``start`` as the manager reads it in one turn: the page, then what its hint names."""
    ids = count()
    monkeypatch.setattr("plainboard.services.tool_outputs.secrets", SimpleNamespace(token_hex=lambda _: f"out{next(ids)}"))
    call = f"TOOL {name} {json.dumps({'ids': [ident]})}"
    page = manager_tool(client, pid, call)
    text = page[page.index(start) :]
    hint = re.search(r"\n… (\d+)/(\d+) chars\. More this turn: read_output\(id='(\w+)', offset=(\d+)\)\.", text)
    if hint is None:
        return text
    shown, size, key, offset = int(hint[1]), int(hint[2]), hint[3], int(hint[4])
    assert shown == offset == hint.start()
    ids = count()  # the same ids again: they count for one turn
    reads = [f"TOOL read_output {json.dumps({'id': key, 'offset': at, 'limit': 5000})}" for at in range(offset, size, 5000)]
    before = len(tool_results(client, manager_of(client, pid)["id"]))
    manager_tool(client, pid, "\n".join([call, *reads]))
    rest = tool_results(client, manager_of(client, pid)["id"])[before + 1 :]
    assert len(rest) == len(reads)
    return text[: hint.start()] + "".join(re.sub(r"\n… \d+/\d+ chars\. More: read_output.*$", "", r) for r in rest)


@pytest.mark.parametrize("size", [3_500, 20_000])
def test_long_comments_are_read_completely_in_the_other_project(client, project, core, monkeypatch, size):
    pid, cid = project["id"], core["id"]
    bug(client, pid)
    (issue,), (report,) = issues(client, cid), reports(client, pid)
    text = long_text(size)
    assert "Reply sent" in tool(client, cid, "reply_issue", issue_id=issue["id"], text=text)
    assert read_all(client, pid, monkeypatch, "list_reports", report["id"], "Line 0 ") == text
    back = text.replace("Line", "Step")
    assert "Sent to Core" in tool(client, pid, "comment_report", report_id=report["id"], text=back)
    assert read_all(client, cid, monkeypatch, "get_issue", issue["id"], "Step 0 ") == back


def test_a_ticket_says_where_the_rest_of_a_shortened_comment_is(client, project, core):
    pid, cid = project["id"], core["id"]
    bug(client, pid)
    (issue,), (report,) = issues(client, cid), reports(client, pid)
    hint = f"20000 characters in all. The manager reads the rest with get_issue, issue id {issue['id']}."
    tool(client, pid, "comment_report", report_id=report["id"], text=long_text(20_000))
    task = client.post(f"/api/projects/{cid}/issues/{issue['id']}/ticket", json={}).json()
    assert hint in client.get(f"/api/tasks/{task['id']}").json()["description"]
    tool(client, pid, "comment_report", report_id=report["id"], text=long_text(20_000))
    tool(client, pid, "comment_report", report_id=report["id"], text="Short")
    long, short = client.get(f"/api/tasks/{task['id']}").json()["comments"][-2:]
    assert hint in long["body"] and long["body"].endswith("…") and "Shortened" not in short["body"]
