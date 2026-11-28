"""Telegram (#23-#25): linking the admin, the live status, pushes and answers, against a fake Bot API."""

import asyncio
import json

import httpx


class FakeTelegram:
    """Answers the Bot API calls PlainBoard makes and keeps them."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.next_id = 100

    async def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        ctype = request.headers.get("content-type", "")
        params = json.loads(request.content or b"{}") if ctype.startswith("application/json") else {"multipart": True}
        if method == "getUpdates":
            await asyncio.sleep(0.2)  # long polling, as far as a test needs it
            return httpx.Response(200, json={"ok": True, "result": []})
        self.calls.append((method, params))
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


def test_a_reply_answers_in_words_and_an_answer_in_the_web_closes_the_message(client, project):
    fake, watcher = link(client)
    pid = project["id"]
    first = ask(client, pid, question="Name for the city?")
    second = ask(client, pid, question="Launch date?")
    client.portal.call(watcher.tick)
    by_question = {p["text"].split("<b>")[2].split("</b>")[0]: i for i, p in enumerate(fake.sent()) if "Reply to this message" in p["text"]}
    assert set(by_question) == {"Name for the city?", "Launch date?"}
    state = client.portal.call(_state)
    client.portal.call(watcher.handle, message("Neon Harbor", reply_to=state["open"][str(first)]))
    assert client.post(f"/api/decisions/{second}/answer", json={"text": "Friday"}).status_code == 200
    client.portal.call(watcher.tick)
    edits = [p["text"] for p in fake.sent("editMessageText")]
    assert any("✅ <b>Neon Harbor</b>" in t for t in edits)
    assert any("Friday" in t and "answered in PlainBoard" in t for t in edits)
    assert client.portal.call(_state)["open"] == {}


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
    assert [b[0]["text"] for b in [p for p in fake.sent() if "Menu ok?" in p["text"]][0]["reply_markup"]["inline_keyboard"]] == ["Approve", "Request changes"]
