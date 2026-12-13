"""Signals (#227): scripts report to the manager through the project's inbox (services/signals.py)."""

from datetime import timedelta

from conftest import ADMIN_PASSWORD, idle, wait_for
from test_docs import db
from test_flow import chat, manager_of, runner, tool_results
from test_permissions import as_friend, friend, sign_in

API = "/api/v1/signals"


def bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def make_key(client, pid: int, label: str = "nightly") -> str:
    resp = client.post(f"/api/projects/{pid}/signal-keys", json={"label": label})
    assert resp.status_code == 201, resp.text
    return resp.json()["key"]


def send(client, key: str, **body) -> dict:
    resp = client.post(API, json=body, headers=bearer(key))
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def tick(client, minutes: float = 0) -> int:
    from plainboard.models import utcnow

    async def run() -> int:
        return await client.app_ref.state.signals.tick(utcnow() + timedelta(minutes=minutes))

    return client.portal.call(run)


def inbox_of(client, agent_id: int) -> list[str]:
    from plainboard.models import InboxItem
    from sqlalchemy import select

    async def read(s):
        return list(await s.scalars(select(InboxItem.text).where(InboxItem.agent_id == agent_id).order_by(InboxItem.id)))

    return db(client, read)


def manager_tool(client, pid: int, call: str) -> str:
    manager = manager_of(client, pid)
    before = len(tool_results(client, manager["id"]))
    chat(client, manager["id"], call)
    wait_for(lambda: idle(client, pid) and len(tool_results(client, manager["id"])) > before)
    return tool_results(client, manager["id"])[-1]


def test_a_key_sends_signals_to_its_project_only_and_repeats_count_up(client, project):
    from plainboard.models import SignalKey, utcnow
    from sqlalchemy import update

    pid = project["id"]
    key = make_key(client, pid)
    assert key.startswith("pbs_")
    listed = client.get(f"/api/projects/{pid}/signal-keys").json()
    assert [(k["label"], k["key"], k["last_used_at"]) for k in listed] == [("nightly", None, None)]

    client.cookies.clear()  # a script has no login
    assert client.post(API, json={"title": "x"}).status_code == 401
    assert client.post(API, json={"title": "x"}, headers=bearer("pbs_nonsense")).status_code == 401
    assert client.post(API, json={"title": " "}, headers=bearer(key)).status_code == 422
    assert client.post(API, json={"title": "x", "severity": "fatal"}, headers=bearer(key)).status_code == 422
    first = client.post(API, json={"title": "Backup failed", "text": "disk full", "severity": "warn", "dedupe_key": "backup"}, headers=bearer(key))
    assert first.status_code == 201 and first.json() == {"id": first.json()["id"], "deduplicated": False, "count": 1}
    again = client.post(API, json={"title": "Backup failed again", "severity": "error", "dedupe_key": "backup"}, headers=bearer(key))
    assert again.status_code == 200 and again.json() == {"id": first.json()["id"], "deduplicated": True, "count": 2}
    other = send(client, key, title="Parity ok", category="parity")
    assert other["id"] != first.json()["id"]

    # Multipart with files, the text as a file too; a long text keeps its beginning, the whole one is a file.
    long = "line\n" * 2000
    resp = client.post(API, headers=bearer(key), data={"title": "Nightly comparison", "source": "mini-pc"}, files=[("text", ("summary.md", long.encode(), "text/markdown")), ("file", ("report.log", b"diff", "text/plain"))])
    assert resp.status_code == 201, resp.text
    with_files = resp.json()["id"]

    sign_in(client, "admin", ADMIN_PASSWORD)
    page = client.get(f"/api/projects/{pid}/signals").json()
    assert page["total"] == 3 and page["counts"] == {"error": 1, "info": 2} and page["categories"] == ["parity"] and page["sources"] == ["mini-pc", "nightly"]
    newest = page["items"][0]
    assert (newest["id"], newest["source"], newest["files"]) == (with_files, "mini-pc", 2)
    detail = client.get(f"/api/projects/{pid}/signals/{with_files}").json()
    assert len(detail["body"]) < 4200 and "signal-text.md" in detail["body"]
    assert sorted(a["filename"] for a in detail["attachments"]) == ["report.log", "signal-text.md"]
    whole = client.get(f"/api/attachments/{[a for a in detail['attachments'] if a['filename'] == 'signal-text.md'][0]['id']}")
    assert whole.status_code == 200 and whole.content == long.encode()
    backup = client.get(f"/api/projects/{pid}/signals/{first.json()['id']}").json()
    assert (backup["title"], backup["severity"], backup["count"]) == ("Backup failed again", "error", 2)
    assert client.get(f"/api/projects/{pid}/signal-keys").json()[0]["last_used_at"]

    # Revoked or expired: refused.
    async def expire(s):
        await s.execute(update(SignalKey).values(expires_at=utcnow() - timedelta(minutes=1)))
        await s.commit()

    db(client, expire)
    assert client.post(API, json={"title": "x"}, headers=bearer(key)).status_code == 401
    second = make_key(client, pid, "ci")
    key_id = [k["id"] for k in client.get(f"/api/projects/{pid}/signal-keys").json() if k["label"] == "ci"][0]
    assert client.delete(f"/api/projects/{pid}/signal-keys/{key_id}").status_code == 204
    assert client.post(API, json={"title": "x"}, headers=bearer(second)).status_code == 401


def test_viewers_read_the_inbox_members_handle_it_owners_keep_the_keys(client, project):
    pid = project["id"]
    key = make_key(client, pid)
    signal = send(client, key, title="Disk at 90 %")
    olga, max_ = friend(client, "olga"), friend(client, "max")
    client.put(f"/api/projects/{pid}/members/{olga['id']}", json={"role": "viewer"})
    client.put(f"/api/projects/{pid}/members/{max_['id']}", json={"role": "member"})

    as_friend(client, "olga")
    assert client.get(f"/api/projects/{pid}/signals").json()["total"] == 1
    assert client.get(f"/api/projects/{pid}/signal-keys").status_code == 403
    assert client.post(f"/api/projects/{pid}/signals/close", json={"ids": [signal["id"]]}).status_code == 403

    as_friend(client, "max")
    assert len(client.get(f"/api/projects/{pid}/signal-keys").json()) == 1
    assert client.post(f"/api/projects/{pid}/signal-keys", json={"label": "mine"}).status_code == 403
    assert client.post(f"/api/projects/{pid}/signals/close", json={"ids": [signal["id"]]}).status_code == 204
    assert client.get(f"/api/projects/{pid}/signals").json()["total"] == 0

    # A key writes into its own project only; the other project's inbox stays empty.
    sign_in(client, "admin", ADMIN_PASSWORD)
    other = client.post("/api/projects", json={"name": "Other"}).json()
    send(client, key, title="Only mine")
    assert client.get(f"/api/projects/{other['id']}/signals").json()["total"] == 0


def test_a_flooding_key_is_stopped_and_the_manager_hears_it_once(client, project, monkeypatch):
    from plainboard.services import signals as signal_service
    from plainboard.services.docs_public import RateLimit

    pid = project["id"]
    key = make_key(client, pid)
    monkeypatch.setattr(signal_service, "LIMITS", RateLimit(3))
    for n in range(3):
        send(client, key, title=f"Loop {n}", dedupe_key="loop")
    refused = client.post(API, json={"title": "Loop"}, headers=bearer(key))
    assert refused.status_code == 429 and int(refused.headers["Retry-After"]) >= 1

    monkeypatch.setattr(signal_service, "LIMITS", RateLimit(1000))
    monkeypatch.setattr(signal_service, "DAILY", 5)
    send(client, key, title="Loop", dedupe_key="loop")
    send(client, key, title="Loop", dedupe_key="loop")
    for _ in range(3):
        assert client.post(API, json={"title": "Loop"}, headers=bearer(key)).status_code == 429
    items = client.get(f"/api/projects/{pid}/signals").json()["items"]
    assert sorted((s["title"], s["count"]) for s in items) == [("Loop", 5), ("Signal key nightly reached its daily limit", 1)]


def test_rules_drop_sort_and_quiet_signals_without_a_model(client, project):
    pid = project["id"]
    key = make_key(client, pid)
    added = manager_tool(client, pid, 'TOOL signal_rules {"action": "dismiss", "source": "nightly", "title_contains": "ok"}')
    assert "Added rule" in added and "→ dismiss" in added
    manager_tool(client, pid, 'TOOL signal_rules {"action": "category", "value": "parity", "title_contains": "parity"}')
    manager_tool(client, pid, 'TOOL signal_rules {"action": "quiet", "severity": "info"}')
    assert "needs at least one" in manager_tool(client, pid, 'TOOL signal_rules {"action": "quiet"}')

    assert send(client, key, title="Check ok") == {"id": None, "deduplicated": False, "count": 0, "dropped": True}
    parity = send(client, key, title="Parity: 3 deviations", severity="warn")
    quiet = send(client, key, title="Disk at 50 %")
    items = {s["id"]: s for s in client.get(f"/api/projects/{pid}/signals").json()["items"]}
    assert set(items) == {parity["id"], quiet["id"]} and items[parity["id"]]["category"] == "parity"
    manager = manager_of(client, pid)
    assert tick(client) == 1
    (note,) = [t for t in inbox_of(client, manager["id"]) if t.startswith("Signals:")]
    assert "Parity: 3 deviations" in note and "Disk at 50" not in note  # the quiet one waits in the inbox, untold
    assert "(1 hits)" in manager_tool(client, pid, "TOOL signal_rules {}")


def test_new_signals_come_bundled_and_only_an_error_wakes_the_manager(client, project):
    pid = project["id"]
    key = make_key(client, pid)
    manager = manager_of(client, pid)
    fake = runner(client)
    wait_for(lambda: idle(client, pid))
    turns = len(fake.specs)

    send(client, key, title="Parity: 2 deviations", severity="warn")
    send(client, key, title="Benchmark slower", severity="info")
    assert tick(client) == 1
    (note,) = [t for t in inbox_of(client, manager["id"]) if t.startswith("Signals:")]
    assert "2 new" in note and "[warn] Parity: 2 deviations" in note and "disk" not in note
    assert len(fake.specs) == turns  # no turn of its own
    assert tick(client, 1) == 0  # nothing new

    # A burst within the window waits for one note; an error in it wakes the manager, once per window.
    send(client, key, title="Prod: 500 errors", severity="error", text="Traceback ...")
    for n in range(12):
        send(client, key, title=f"Deviation {n}", severity="warn")
    assert tick(client, 2) == 0
    assert tick(client, 6) == 1
    wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 1)
    told = fake.specs[-1].prompt
    assert "13 new" in told and "1 error" in told and "Traceback" not in told and "look at it now" in told
    send(client, key, title="Prod: still 500 errors", severity="error")
    assert tick(client, 12) == 1  # a note, but no second turn within the quarter hour
    wait_for(lambda: idle(client, pid))
    assert len(fake.specs) == turns + 1

    # Every manager turn shows the counts, never a text.
    chat(client, manager["id"], "SAY ok")
    wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 2)
    assert "Signals: 16 open in the inbox (2 error, 13 warn, 1 info): list_signals." in fake.specs[-1].prompt

    # Paused: they wait and come afterwards.
    client.post(f"/api/projects/{pid}/pause")
    send(client, key, title="During the pause", severity="error")
    assert tick(client, 30) == 0
    client.delete(f"/api/projects/{pid}/pause")
    assert tick(client, 31) == 1

    # What lies there for a day is mentioned again, without a turn.
    wait_for(lambda: idle(client, pid))
    turns = len(fake.specs)
    tick(client, 60 * 25)
    assert "lie there for over a day" in inbox_of(client, manager["id"])[-1]
    assert len(fake.specs) == turns


def test_the_manager_groups_reads_and_handles_signals_in_bulk(client, project):
    pid = project["id"]
    key = make_key(client, pid)
    for n in range(3):
        send(client, key, title=f"Parity: world {n} differs", severity="warn", category="parity", text=f"world {n}: 12 blocks")
    status = send(client, key, title="Nightly check ok", category="status")
    resp = client.post(API, headers=bearer(key), data={"title": "Prod crash", "severity": "error", "text": "Traceback: boom"}, files=[("file", ("crash.log", b"boom", "text/plain"))])
    crash = resp.json()["id"]

    grouped = manager_tool(client, pid, 'TOOL list_signals {"group_by": "category"}')
    assert "- parity: 3 signals" in grouped and "- status: 1 signals" in grouped and "- (none): 1 signals" in grouped and "Traceback" not in grouped
    lines = manager_tool(client, pid, 'TOOL list_signals {"severity": "warn+", "limit": 2}')
    assert lines.count("\n- ") == 1 and "(2 of 4; offset=2 for more)" in lines and "12 blocks" not in lines
    full = manager_tool(client, pid, f'TOOL get_signal {{"ids": [{crash}]}}')
    assert "Traceback: boom" in full and "crash.log (4 bytes): " in full
    assert client.get(f"/api/projects/{pid}/signals/{crash}").json()["status"] == "read"

    assert "category set on 3" in manager_tool(client, pid, 'TOOL update_signals {"category": "parity", "set_category": "worlds"}')
    made = manager_tool(client, pid, 'TOOL signal_to_ticket {"category": "worlds", "title": "Worlds differ from vanilla", "labels": ["parity"]}')
    assert "made from 3 signals" in made
    ticket = client.get(f"/api/projects/{pid}/tasks").json()[-1]
    assert ticket["title"] == "Worlds differ from vanilla" and ticket["labels"] == ["parity"] and ticket["status"] == "backlog"
    detail = client.get(f"/api/tasks/{ticket['id']}").json()
    assert all(f"world {n}: 12 blocks" in detail["description"] for n in range(3))

    # A later signal goes onto the same ticket, with its file.
    added = manager_tool(client, pid, f'TOOL signal_to_ticket {{"ids": [{crash}], "ticket_number": {ticket["number"]}}}')
    assert "added to" in added and "(1 files moved)" in added
    files = client.get(f"/api/tasks/{ticket['id']}").json()["attachments"]
    assert [a["filename"] for a in files] == ["crash.log"]
    assert client.get(f"/api/attachments/{files[0]['id']}").content == b"boom"

    # Seen, nothing to do: closed. Handled signals are gone from the inbox.
    assert "Closed 1 signals; 0 open." in manager_tool(client, pid, f'TOOL close_signals {{"ids": [{status["id"]}]}}')
    assert client.get(f"/api/projects/{pid}/signals").json()["total"] == 0
    assert "No signal matches." in manager_tool(client, pid, "TOOL list_signals {}")


def test_the_manager_makes_keys_and_the_retention_deletes_what_nobody_handled(client, project):
    from plainboard.models import Attachment, Signal, utcnow
    from sqlalchemy import func, select, update

    pid = project["id"]
    client.get(f"/api/projects/{pid}/signals", headers={"Host": "board.example.org"})  # where people open it
    made = manager_tool(client, pid, 'TOOL signal_keys {"create": "prod-server", "days": 30}')
    secret = made.split("Key 'prod-server': ")[1].split()[0]
    assert secret.startswith("pbs_") and "http://board.example.org/api/v1/signals" in made and "--max-time 10" in made and "|| true" in made
    assert "prod-server …" in made and "expires" in made
    old = client.post(API, headers=bearer(secret), data={"title": "Old"}, files=[("file", ("old.log", b"old", "text/plain"))]).json()["id"]
    send(client, secret, title="Fresh")

    async def age(s):
        await s.execute(update(Signal).where(Signal.id == old).values(last_at=utcnow() - timedelta(days=31)))
        await s.commit()

    db(client, age)
    tick(client)
    titles = [s["title"] for s in client.get(f"/api/projects/{pid}/signals").json()["items"]]
    assert titles == ["Fresh"]

    async def files(s):
        return await s.scalar(select(func.count(Attachment.id)).where(Attachment.project_id == pid))

    assert db(client, files) == 0
    assert any("nobody handled for 30 days were deleted" in t for t in inbox_of(client, manager_of(client, pid)["id"]))
    assert client.patch(f"/api/projects/{pid}", json={"signal_retention_days": 0}).json()["signal_retention_days"] == 0
    assert "Revoked key prod-server" in manager_tool(client, pid, 'TOOL signal_keys {"revoke": "prod-server"}')
    assert client.post(API, json={"title": "x"}, headers=bearer(secret)).status_code == 401
    assert client.get(f"/api/projects/{pid}/signals/count").json() == {"info": 1}
