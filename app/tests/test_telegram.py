"""Telegram (#23-#25): linking the admin, the live status, pushes and answers, against a fake Bot API."""

import asyncio
import json

import httpx


class FakeTelegram:
    """Answers the Bot API calls PlainBoard makes and keeps them."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.next_id = 100
        self.refuse: dict[str, int] = {}  # method -> how many of its next calls Telegram refuses

    async def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        ctype = request.headers.get("content-type", "")
        params = json.loads(request.content or b"{}") if ctype.startswith("application/json") else {"multipart": True}
        if method == "getUpdates":
            await asyncio.sleep(0.2)  # long polling, as far as a test needs it
            return httpx.Response(200, json={"ok": True, "result": []})
        self.calls.append((method, params))
        if self.refuse.get(method, 0) > 0:
            self.refuse[method] -= 1
            return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: try again"})
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 1, "is_bot": True, "username": "pb_test_bot"}})
        if method in ("sendMessage", "sendPhoto"):
            self.next_id += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": self.next_id}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def sent(self, method: str = "sendMessage") -> list[dict]:
        return [p for m, p in self.calls if m == method]


ADMIN_TG = {"id": 4242, "first_name": "Ada"}


def setup(client) -> tuple[FakeTelegram, object]:
    fake = FakeTelegram()
    watcher = client.app_ref.state.telegram
    watcher.client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    resp = client.put("/api/settings/telegram", json={"token": "123:abc", "web_url": "https://pb.example"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["bot"] == "pb_test_bot" and resp.json()["linked"] is None
    return fake, watcher


def message(text: str, sender: dict = ADMIN_TG, reply_to: int | None = None) -> dict:
    msg = {"message_id": 1, "from": sender, "chat": {"id": sender["id"], "type": "private"}, "text": text}
    if reply_to:
        msg["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": 1, "message": msg}


def link(client) -> tuple[FakeTelegram, object]:
    fake, watcher = setup(client)
    code = client.post("/api/settings/telegram/code").json()["code"]
    client.portal.call(watcher.handle, message(code))
    return fake, watcher


def ask(client, pid: int, **values) -> int:
    from plainboard.db import sessionmaker
    from plainboard.models import Task
    from plainboard.services import decisions

    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Menu", "status": "review"}).json()

    async def make():
        async with sessionmaker()() as s:
            return (await decisions.create(s, await s.get(Task, task["id"]), **values)).id

    return client.portal.call(make)


def test_the_admin_links_with_a_code_and_strangers_are_ignored(client):
    fake, watcher = setup(client)
    client.portal.call(watcher.handle, message("/start"))
    assert "Settings → Telegram" in fake.sent()[-1]["text"]
    code = client.post("/api/settings/telegram/code").json()["code"]
    client.portal.call(watcher.handle, message("WRONG000"))
    stranger = {"id": 999, "first_name": "Eve"}
    client.portal.call(watcher.handle, message(code, sender=stranger))  # a stranger with the code links themselves: the code is the secret
    assert client.get("/api/settings/telegram").json()["linked"]["tg_name"] == "Eve"
    client.delete("/api/settings/telegram/link")

    code = client.post("/api/settings/telegram/code").json()["code"]
    client.portal.call(watcher.handle, message(code))
    linked = client.get("/api/settings/telegram").json()["linked"]
    assert linked == {"name": "Admin", "tg_name": "Ada"}
    assert any("Linked to <b>Admin</b>" in p["text"] for p in fake.sent())
    status = fake.sent()[-1]
    assert status["text"].startswith("<b>PlainBoard</b>") and status["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "r"
    assert fake.sent("pinChatMessage")

    before = len(fake.calls)
    client.portal.call(watcher.handle, message("/status", sender=stranger))
    assert len(fake.calls) == before  # after the link, only the admin is heard
    # What the watcher keeps is never in the settings everyone reads.
    assert not {"telegram_state", "telegram_link", "telegram_code"} & set(client.get("/api/settings").json()["values"])


def test_a_request_is_pushed_once_with_buttons_and_answered_from_telegram(client, project):
    from plainboard.schemas import DecisionOption

    fake, watcher = link(client)
    pid = project["id"]
    decision_id = ask(client, pid, question="Which colour?", details="For the menu", options=[DecisionOption(label="Red"), DecisionOption(label="Blue")])
    client.portal.call(watcher.tick)
    client.portal.call(watcher.tick)
    pushed = [p for p in fake.sent() if "Which colour?" in p["text"]]
    assert len(pushed) == 1
    assert [b[0]["text"] for b in pushed[0]["reply_markup"]["inline_keyboard"]] == ["Red", "Blue"]
    assert "https://pb.example/?project=" in pushed[0]["text"]

    query = {"update_id": 2, "callback_query": {"id": "q1", "from": ADMIN_TG, "data": f"a:{decision_id}:1"}}
    client.portal.call(watcher.handle, query)
    task_decisions = [d for t in client.get(f"/api/projects/{pid}/tasks").json() for d in client.get(f"/api/tasks/{t['id']}").json()["decisions"]]
    (answered,) = [d for d in task_decisions if d["id"] == decision_id]
    assert (answered["status"], answered["answer_option"]) == ("answered", 1)
    assert "✅ <b>Blue</b>" in fake.sent("editMessageText")[-1]["text"]


def test_markdown_becomes_telegrams_html_and_the_rest_is_escaped():
    from plainboard.services.telegram import md

    text = "## Plan\n- **Bold** and *it* <b>raw</b> & `a<b`\n1. [Docs](https://x.example/?a=1&b=2)\n```\nif a < b:\n```"
    assert md(text) == (
        "<b>Plan</b>\n• <b>Bold</b> and <i>it</i> &lt;b&gt;raw&lt;/b&gt; &amp; <code>a&lt;b</code>\n"
        '1. <a href="https://x.example/?a=1&amp;b=2">Docs</a>\n<pre>if a &lt; b:</pre>'
    )
    assert md("snake_case_name and 2 * 3 * 4") == "snake_case_name and 2 * 3 * 4"


def test_a_request_lists_every_option_once_one_is_described(client, project):
    from plainboard.schemas import DecisionOption

    fake, watcher = link(client)
    options = [DecisionOption(label="Approve"), DecisionOption(label="Request changes", description="Say **what**")]
    ask(client, project["id"], question="Menu ok?", kind="review", details="See `menu.png`", options=options, no_evidence_reason="Text only")
    client.portal.call(watcher.tick)
    (pushed,) = [p for p in fake.sent() if "Menu ok?" in p["text"]]
    assert "1. <b>Approve</b>\n2. <b>Request changes</b>: Say <b>what</b>" in pushed["text"]
    assert "See <code>menu.png</code>" in pushed["text"]


def test_a_reply_goes_to_the_supervisor_which_proposes_the_answer(client, project):
    """A reply to a request is about that request (#29): the supervisor proposes the answer, a press sends it."""
    fake, watcher = link(client)
    pid = project["id"]
    first = ask(client, pid, question="Name for the city?")
    second = ask(client, pid, question="Launch date?")
    client.portal.call(watcher.tick)
    by_question = {p["text"].split("<b>")[2].split("</b>")[0]: i for i, p in enumerate(fake.sent()) if "Reply to this message" in p["text"]}
    assert set(by_question) == {"Name for the city?", "Launch date?"}
    state = client.portal.call(_state)
    reply = "Neon Harbor\nSAY I propose that as your answer.\nTOOL propose_answer " + json.dumps({"id": first, "text": "Neon Harbor"})
    client.portal.call(watcher.handle, message(reply, reply_to=state["open"][str(first)]))
    proposal = _proposal_sent(client, fake)
    assert f"About request R{first}" in client.app_ref.state.runner.specs[-1].prompt
    assert _decision(client, first)["status"] == "open"  # nothing sent yet
    assert [b["text"] for b in proposal["reply_markup"]["inline_keyboard"][0]] == ["Send", "Change", "No"]
    assert any("I propose that as your answer" in p["text"] for p in fake.sent())

    data = proposal["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    client.portal.call(watcher.handle, {"update_id": 3, "callback_query": {"id": "q1", "from": ADMIN_TG, "data": data}})
    assert (_decision(client, first)["status"], _decision(client, first)["answer_text"]) == ("answered", "Neon Harbor")
    assert client.post(f"/api/decisions/{second}/answer", json={"text": "Friday"}).status_code == 200
    client.portal.call(watcher.tick)
    edits = [p["text"] for p in fake.sent("editMessageText")]
    assert any("✅ <i>Answered" in t for t in edits)  # the proposal lost its buttons
    assert any("Neon Harbor" in t and "answered in PlainBoard" in t for t in edits)
    assert any("Friday" in t and "answered in PlainBoard" in t for t in edits)
    assert client.portal.call(_state)["open"] == {} and client.portal.call(_state)["props"] == {}


def test_a_message_asks_the_supervisor_and_a_proposal_can_be_changed_or_dropped(client, project):
    fake, watcher = link(client)
    client.portal.call(watcher.handle, message("why is nothing running?\nSAY **Nothing** is paused, see `overview`."))
    _wait(client, lambda: any("<b>Nothing</b> is paused, see <code>overview</code>." in p["text"] for p in fake.sent()))
    assert fake.sent("sendChatAction")

    client.portal.call(watcher.handle, message("we need dark mode\nTOOL propose_ticket " + json.dumps({"project": "Demo Project", "title": "Dark mode"})))
    proposal = _proposal_sent(client, fake)
    change = proposal["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
    client.portal.call(watcher.handle, {"update_id": 4, "callback_query": {"id": "q2", "from": ADMIN_TG, "data": change}})
    prompt = fake.sent()[-1]
    assert prompt["reply_markup"]["force_reply"] and "What should change" in prompt["text"]
    prompt_id = fake.next_id
    before = len(client.app_ref.state.runner.specs)
    client.portal.call(watcher.handle, message("priority high\nTOOL propose_ticket " + json.dumps({"project": "Demo Project", "title": "Dark mode", "priority": "high"}), reply_to=prompt_id))
    _wait(client, lambda: len(client.app_ref.state.runner.specs) == before + 1)
    assert "Change P" in client.app_ref.state.runner.specs[-1].prompt and "priority high" in client.app_ref.state.runner.specs[-1].prompt
    assert any("Replaced by a changed proposal" in p["text"] for p in fake.sent("editMessageText"))
    second = _proposal_sent(client, fake, nth=2)
    no = second["reply_markup"]["inline_keyboard"][0][2]["callback_data"]
    client.portal.call(watcher.handle, {"update_id": 5, "callback_query": {"id": "q3", "from": ADMIN_TG, "data": no}})
    assert client.get(f"/api/projects/{project['id']}/tasks").json() == []  # never created
    assert [p["status"] for p in client.get("/api/supervisor/proposals").json()] == ["declined", "declined"]

    client.portal.call(watcher.handle, message("/neu"))
    assert "New conversation" in fake.sent()[-1]["text"]


def test_without_a_model_a_reply_is_only_proposed_as_the_answer(client, project, monkeypatch):
    import time

    from plainboard.services import accounts

    fake, watcher = link(client)
    first = ask(client, project["id"], question="Name for the city?")
    client.portal.call(watcher.tick)
    state = client.portal.call(_state)

    async def used_up(session, agent, where=None):
        return int(time.time()) + 3600

    monkeypatch.setattr(accounts, "used_up_until", used_up)
    client.portal.call(watcher.handle, message("What are my options here?", reply_to=state["open"][str(first)]))
    assert _decision(client, first)["status"] == "open"  # a question is never taken as the answer
    note, proposal = fake.sent()[-2:]
    assert "no model right now" in note["text"]
    assert "What are my options here?" in proposal["text"]
    no = proposal["reply_markup"]["inline_keyboard"][0][2]["callback_data"]
    client.portal.call(watcher.handle, {"update_id": 2, "callback_query": {"id": "q1", "from": ADMIN_TG, "data": no}})
    assert _decision(client, first)["status"] == "open"

    client.portal.call(watcher.handle, message("Neon Harbor", reply_to=state["open"][str(first)]))
    assert _decision(client, first)["status"] == "open"
    send = fake.sent()[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    client.portal.call(watcher.handle, {"update_id": 3, "callback_query": {"id": "q2", "from": ADMIN_TG, "data": send}})
    assert (_decision(client, first)["status"], _decision(client, first)["answer_text"]) == ("answered", "Neon Harbor")
    client.portal.call(watcher.handle, message("what is going on?"))
    assert "plain status" in fake.sent()[-1]["text"]


def _wait(client, predicate, timeout: float = 10.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


def _proposal_sent(client, fake, nth: int = 1) -> dict:
    def found() -> list[dict]:
        return [p for p in fake.sent() if p.get("reply_markup") and str(p["reply_markup"].get("inline_keyboard", [[{}]])[0][0].get("callback_data", "")).startswith("p:")]

    _wait(client, lambda: len(found()) >= nth)
    return found()[nth - 1]


def _decision(client, decision_id: int) -> dict:
    for task in client.get("/api/projects").json() and [t for p in client.get("/api/projects").json() for t in client.get(f"/api/projects/{p['id']}/tasks").json()]:
        for decision in client.get(f"/api/tasks/{task['id']}").json()["decisions"]:
            if decision["id"] == decision_id:
                return decision
    raise AssertionError("no such decision")


async def _state():
    from plainboard.db import sessionmaker
    from plainboard.services import telegram

    async with sessionmaker()() as s:
        return await telegram.state(s)


def test_an_alarm_rings_once_it_holds_and_says_when_it_is_over(client, project):
    fake, watcher = link(client)
    pid = project["id"]
    assert client.post(f"/api/projects/{pid}/pause").status_code == 200
    client.portal.call(watcher.tick)
    assert not [p for p in fake.sent() if p["text"].startswith("⚠️")]  # once is not yet an alarm
    client.portal.call(watcher.tick)
    (alarm,) = [p for p in fake.sent() if p["text"].startswith("⚠️")]
    assert "paused" in alarm["text"]
    assert "⛔" in fake.sent("editMessageText")[-1]["text"]  # the live status shows it too
    client.delete(f"/api/projects/{pid}/pause")
    client.portal.call(watcher.tick)
    assert [p for p in fake.sent() if p["text"].startswith("✅ Over")]



def test_a_request_shows_its_current_pictures(client, project):
    fake, watcher = link(client)
    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Menu", "status": "review"}).json()
    old = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("menu.png", b"\x89PNG one", "image/png")}).json()[0]
    new = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("menu.png", b"\x89PNG two", "image/png")}).json()[0]
    assert new["replaces_id"] == old["id"]

    from plainboard.db import sessionmaker
    from plainboard.models import Task
    from plainboard.services import decisions

    async def make():
        async with sessionmaker()() as s:
            await decisions.create(s, await s.get(Task, task["id"]), "Menu ok?", kind="review", attachment_ids=[new["id"]])

    client.portal.call(make)
    client.portal.call(watcher.tick)
    assert len(fake.sent("sendPhoto")) == 1

    async def ask_old():  # asked before a newer version came: the app shows the current one (#21)
        async with sessionmaker()() as s:
            draft = (await decisions.create(s, await s.get(Task, task["id"]), "Hud ok?", kind="review", attachment_ids=[hud["id"]])).id
        return draft

    hud = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("hud.png", b"\x89PNG one", "image/png")}).json()[0]
    client.portal.call(ask_old)
    hud2 = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("hud.png", b"\x89PNG two", "image/png")}).json()[0]
    client.cookies.clear()
    body = client.get("/api/telegram/app/overview", headers={"X-Telegram-Init-Data": signed(ADMIN_TG)}).json()
    assert [r["decision"]["attachment_ids"] for r in body["requests"] if r["decision"]["question"] == "Hud ok?"] == [[hud2["id"]]]
    assert [b[0]["text"] for b in [p for p in fake.sent() if "Menu ok?" in p["text"]][0]["reply_markup"]["inline_keyboard"]] == ["Approve", "Request changes"]


def test_evidence_telegram_cannot_photograph_is_still_answerable_in_the_chat(client, project):
    from plainboard.db import sessionmaker
    from plainboard.models import Task
    from plainboard.services import decisions

    fake, watcher = link(client)
    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Menu", "status": "review"}).json()
    spec = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("spec.pdf", b"%PDF-1.4", "application/pdf")}).json()[0]

    async def make():
        async with sessionmaker()() as s:
            return (await decisions.create(s, await s.get(Task, task["id"]), "Spec ok?", kind="review", attachment_ids=[spec["id"]])).id

    decision_id = client.portal.call(make)
    client.portal.call(watcher.tick)
    (pushed,) = [p for p in fake.sent() if "Spec ok?" in p["text"]]
    assert not fake.sent("sendPhoto")  # a PDF is evidence, but no picture
    approve = pushed["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    client.portal.call(watcher.handle, {"update_id": 2, "callback_query": {"id": "q1", "from": ADMIN_TG, "data": approve}})
    (answered,) = [d for d in client.get(f"/api/tasks/{task['id']}").json()["decisions"] if d["id"] == decision_id]
    assert answered["status"] == "answered"


def test_a_request_from_before_evidence_was_tracked_is_shown_again(client, project):
    from plainboard.db import sessionmaker
    from plainboard.models import Task
    from plainboard.services import decisions, telegram

    fake, watcher = link(client)
    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Menu", "status": "review"}).json()
    old = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("menu.png", b"\x89PNG one", "image/png")}).json()[0]

    async def make():
        async with sessionmaker()() as s:
            return (await decisions.create(s, await s.get(Task, task["id"]), "Menu ok?", kind="review", attachment_ids=[old["id"]])).id

    decision_id = client.portal.call(make)
    client.portal.call(watcher.tick)
    assert len(fake.sent("sendPhoto")) == 1

    async def forget():  # what an answer from the version before this tracking looks like
        async with sessionmaker()() as s:
            st = await telegram.state(s)
            st["request_files"] = {}
            await telegram.save_state(s, st)

    client.portal.call(forget)
    new = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("menu.png", b"\x89PNG two", "image/png")}).json()[0]
    press = {"update_id": 2, "callback_query": {"id": "q1", "from": ADMIN_TG, "data": f"a:{decision_id}:0"}}
    client.portal.call(watcher.handle, press)
    assert len(fake.sent("sendPhoto")) == 2  # shown again, now with the current picture
    (decision,) = [d for d in client.get(f"/api/tasks/{task['id']}").json()["decisions"] if d["id"] == decision_id]
    assert decision["status"] == "open"  # the old press did not confirm evidence it never saw

    client.portal.call(watcher.handle, press)  # now the evidence in the chat is the one the answer matches
    (answered,) = [d for d in client.get(f"/api/tasks/{task['id']}").json()["decisions"] if d["id"] == decision_id]
    assert (answered["status"], answered["attachment_ids"]) == ("answered", [new["id"]])


def signed(user: dict, bot_token: str = "123:abc", age: int = 0) -> str:
    """initData as Telegram signs it for a Mini App."""
    import hashlib
    import hmac
    import time
    from urllib.parse import urlencode

    fields = {"auth_date": str(int(time.time()) - age), "query_id": "AAH", "user": json.dumps(user)}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    return urlencode({**fields, "hash": hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()})


def test_the_mini_app_lets_in_only_the_linked_admin_with_fresh_signed_data(client, project):
    from plainboard.schemas import DecisionOption

    link(client)
    pid = project["id"]
    decision_id = ask(client, pid, question="Which colour?", options=[DecisionOption(label="Red")], details="x")
    client.cookies.clear()  # the Mini App has no login cookie

    def get(init: str | None):
        return client.get("/api/telegram/app/overview", headers={"X-Telegram-Init-Data": init} if init is not None else {})

    assert get(None).status_code == 401
    assert get(signed({"id": 999})).status_code == 401  # someone else
    assert get(signed(ADMIN_TG, bot_token="999:other")).status_code == 401  # not signed with this bot's token
    assert get(signed(ADMIN_TG, age=3 * 86400)).status_code == 401  # too old
    tampered = signed(ADMIN_TG).replace("query_id=AAH", "query_id=XYZ")
    assert get(tampered).status_code == 401

    ok = get(signed(ADMIN_TG))
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["user"] == "Admin" and [r["decision"]["question"] for r in body["requests"]] == ["Which colour?"]
    resp = client.post(f"/api/telegram/app/decisions/{decision_id}/answer", json={"option_index": 0}, headers={"X-Telegram-Init-Data": signed(ADMIN_TG)})
    assert resp.status_code == 200 and resp.json()["status"] == "answered"
    # Nothing else of PlainBoard opens with it.
    assert client.get(f"/api/projects/{pid}/tasks", headers={"X-Telegram-Init-Data": signed(ADMIN_TG)}).status_code == 401


def test_the_mini_app_address_must_be_https_and_sets_the_menu_button(client):
    fake, watcher = link(client)
    assert client.put("/api/settings/telegram", json={"public_url": "http://board.example"}).status_code == 400
    assert client.put("/api/settings/telegram", json={"public_url": "https://board.example/"}).status_code == 200
    client.portal.call(watcher.tick)
    (menu,) = [p for m, p in fake.calls if m == "setChatMenuButton" and p["menu_button"].get("type") == "web_app"]
    assert menu["menu_button"]["web_app"]["url"] == "https://board.example/tg"
    status = fake.sent("editMessageText")[-1] if fake.sent("editMessageText") else fake.sent()[-1]
    assert status["reply_markup"]["inline_keyboard"][0][1]["web_app"]["url"] == "https://board.example/tg"


def test_long_request_has_complete_telegram_html(client, project):
    from html.parser import HTMLParser

    from plainboard.schemas import DecisionOption

    class Balanced(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.tags = []

        def handle_starttag(self, tag, attrs):
            self.tags.append(tag)

        def handle_endtag(self, tag):
            assert self.tags.pop() == tag

        def handle_data(self, data):
            assert "&" not in data  # an ampersand always belongs to a complete entity

    fake, watcher = link(client)
    options = [DecisionOption(label="Review", description="**" + "😂&" * 110 + "**")] * 10
    ask(client, project["id"], question="Long Telegram review", details="**" + "&" * 1400 + "**", options=options)
    client.portal.call(watcher.tick)
    (text,) = [p["text"] for p in fake.sent() if "Long Telegram review" in p["text"]]
    assert len(text.encode("utf-16-le")) // 2 <= 4096
    assert "…" in text and text.endswith("</i>")
    parser = Balanced()
    parser.feed(text)
    parser.close()
    assert not parser.tags


def test_telegram_notifies_only_terminal_cutoffs(client, project, monkeypatch):
    from plainboard.models import Assignment, Run, RunStatus, RunTrigger
    from plainboard.orchestration.run_manager import Outcome
    from plainboard.services import telegram as tg
    from test_mcp_server import db

    fake, watcher = link(client)
    runs = client.app_ref.state.runs
    agents = client.get(f"/api/projects/{project['id']}/agents").json()
    agent = agents[0]["id"]
    assert client.put("/api/settings", json={"values": {"limit_retries": 1}}).status_code == 200

    async def report_before_assignment_hook(s, run, limit_attempt=None):
        # Poll after the failed run is visible, before any further assignment work can commit.
        await watcher._failed_runs(s, tg.Bot("123:abc", watcher.client))

    monkeypatch.setattr(runs, "_after_run", report_before_assignment_hook)

    async def finish(s):
        a = Assignment(project_id=project["id"], agent_id=agent, title="Test cutoff", instructions="")
        chat_assignment = Assignment(project_id=project["id"], agent_id=agent, title="Chat cutoff", instructions="")
        s.add_all([a, chat_assignment])
        await s.flush()
        for trigger, assigned, error in [
            (RunTrigger.ASSIGNMENT, None, "Unassigned cutoff"),
            (RunTrigger.CHAT, chat_assignment.id, "Chat cutoff"),
            (RunTrigger.ASSIGNMENT, a.id, "Quiet cutoff"),
            (RunTrigger.WAKE, a.id, "Last cutoff"),
        ]:
            run = Run(project_id=project["id"], agent_id=agent, status=RunStatus.RUNNING, trigger=trigger, assignment_id=assigned)
            s.add(run)
            await s.commit()
            await runs._finish(run.id, Outcome(error=error, limited=True))

    # Keep the assignment's retry count independent of the chat and no-assignment cases.
    db(finish)
    sent = "\n".join(p["text"] for p in fake.sent() if "Turn failed" in p["text"])
    assert "Unassigned cutoff" in sent and "Chat cutoff" in sent
    assert "Quiet cutoff" not in sent
    assert "limit retries exhausted" in sent and "Last cutoff" in sent


def test_bot_and_mini_app_reject_evidence_replaced_after_display(client, project):
    from plainboard.models import Task
    from plainboard.services import decisions
    from test_mcp_server import db

    fake, watcher = link(client)
    task = client.post(f"/api/projects/{project['id']}/tasks", json={"title": "Menu"}).json()

    def upload(data: bytes) -> int:
        response = client.post(f"/api/tasks/{task['id']}/attachments", files={"files": ("menu.png", data, "image/png")})
        assert response.status_code == 201
        return response.json()[0]["id"]

    old = upload(b"first")

    async def request(s):
        return (await decisions.create(s, await s.get(Task, task["id"]), "Approve this menu?", kind="review", attachment_ids=[old])).id

    decision_id = db(request)
    client.portal.call(watcher.tick)
    assert fake.sent("sendPhoto")
    new = upload(b"second")
    client.portal.call(watcher.handle, {"update_id": 9, "callback_query": {"id": "stale", "from": ADMIN_TG, "data": f"a:{decision_id}:0"}})
    assert "attachments changed" in fake.sent("answerCallbackQuery")[-1]["text"]
    url = f"/api/telegram/app/decisions/{decision_id}/answer"
    headers = {"X-Telegram-Init-Data": signed(ADMIN_TG)}
    assert client.post(url, headers=headers, json={"option_index": 0, "attachment_ids": [old]}).status_code == 409
    answer = client.post(url, headers=headers, json={"option_index": 0, "attachment_ids": [new]})
    assert answer.status_code == 200 and answer.json()["attachment_ids"] == [new]


def test_the_supervisor_sends_pictures_with_its_answer(client, project):
    """Issue #51: in Telegram the supervisor shows the pictures a decision or a question is about."""
    fake, watcher = link(client)
    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Menu"}).json()
    files = [("files", ("menu.png", b"\x89PNG one", "image/png")), ("files", ("notes.txt", b"words", "text/plain"))]
    picture, notes = client.post(f"/api/tasks/{task['id']}/attachments", files=files).json()
    ask_ = "What does the menu look like?\nSAY This is the current menu.\nTOOL show_files " + json.dumps({"attachment_ids": [picture["id"], notes["id"]]})
    client.portal.call(watcher.handle, message(ask_))
    _wait(client, lambda: any("This is the current menu" in p["text"] for p in fake.sent()))
    assert len(fake.sent("sendPhoto")) == 1  # the picture; a text file stays in the web chat
    order = [m for m, p in fake.calls if m == "sendPhoto" or (m == "sendMessage" and "This is the current menu" in p["text"])]
    assert order == ["sendPhoto", "sendMessage"]
    client.portal.call(watcher.tick)
    assert len(fake.sent("sendPhoto")) == 1  # once


def test_pictures_telegram_refused_are_tried_again_before_the_answer(client, project):
    """A refused picture counted as sent: the answer went out without it and it was never tried again."""
    fake, watcher = link(client)
    task = client.post(f"/api/projects/{project['id']}/tasks", json={"title": "Menu"}).json()
    (picture,) = client.post(f"/api/tasks/{task['id']}/attachments", files=[("files", ("menu.png", b"\x89PNG one", "image/png"))]).json()
    said = lambda: [p for p in fake.sent() if "The menu." in p["text"]]  # noqa: E731
    ask_ = "Show the menu\nSAY The menu.\nTOOL show_files " + json.dumps({"attachment_ids": [picture["id"]]})

    fake.refuse["sendPhoto"] = 1
    client.portal.call(watcher.handle, message(ask_))
    _wait(client, lambda: len(fake.sent("sendPhoto")) == 1)
    client.portal.call(watcher.tick)
    _wait(client, lambda: len(said()) == 1)
    order = [m for m, p in fake.calls if m == "sendPhoto" or (m == "sendMessage" and "The menu." in p["text"])]
    assert order == ["sendPhoto", "sendPhoto", "sendMessage"]  # refused, sent, and only then the text
    client.portal.call(watcher.tick)
    assert len(fake.sent("sendPhoto")) == 2 and len(said()) == 1  # nothing twice

    # Telegram never takes them: after a few tries the answer goes without, instead of being lost with them.
    before = len(fake.sent("sendPhoto"))
    fake.refuse["sendPhoto"] = 99
    client.portal.call(watcher.handle, message(ask_))
    _wait(client, lambda: len(fake.sent("sendPhoto")) > before)
    for _ in range(4):
        client.portal.call(watcher.tick)
    assert len(said()) == 2 and len(fake.sent("sendPhoto")) == before + 3


def test_the_status_shows_usage_limits_as_bars(client):
    """Issue #51: bare percentages in a row were hard to read on a phone."""
    import time

    from plainboard.db import sessionmaker
    from plainboard.models import Account
    from plainboard.services import limits as limits_service
    from plainboard.services import telegram as tg
    from plainboard_protocol import LimitWindow
    from sqlalchemy import select

    assert tg.bar(0.0) == "🟢 ▱▱▱▱▱▱▱▱" and tg.bar(0.03) == "🟢 ▰▱▱▱▱▱▱▱" and tg.bar(0.5) == "🟢 ▰▰▰▰▱▱▱▱"
    assert tg.bar(0.75) == "🟡 ▰▰▰▰▰▰▱▱" and tg.bar(0.95) == "🔴 ▰▰▰▰▰▰▰▰" and tg.bar(1.7) == "🔴 ▰▰▰▰▰▰▰▰"

    async def body() -> str:
        async with sessionmaker()() as s:
            account = await s.scalar(select(Account).where(Account.label == "Claude"))
            soon = int(time.time()) + 3600
            await limits_service.record(s, account.key, [LimitWindow(name="five_hour", utilization=0.75, resets_at=soon), LimitWindow(name="seven_day", utilization=0.2, resets_at=soon)])
            return await tg.status_body(s, client.app_ref.state.runs.runners)

    lines = client.portal.call(body).splitlines()
    at = lines.index("Claude")
    assert lines[at + 1].startswith("🟡 ▰▰▰▰▰▰▱▱ 5h 75% · resets ") and lines[at + 2].startswith("🟢 ▰▰▱▱▱▱▱▱ 7d 20% · resets ")
