"""The Telegram watcher (#23-#25): polls the bot, keeps the pinned status, sends the pushes. No model.

Long polling (``getUpdates``) needs nothing reachable from outside. Each tick (once a minute) it reads the database
like the board does: the live status is edited only when it changed; new requests, landed tickets, red check runs,
failed turns and standstills are sent once each; alarms are the health check's changes (a state that holds for two
ticks, so a runner that restarts does not ring). Cursors and what was sent live in the ``telegram_state`` setting,
so a restart neither repeats nor loses anything. The texts are in ``services/telegram.py``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..models import Agent, Decision, DecisionStatus, FlowEvent, Landing, Project, Run, RunStatus, Task, User, utcnow
from ..services import decisions as decision_service
from ..services import health as health_service
from ..services import telegram as tg
from ..services import users as user_service
from ..services.errors import ServiceError
from ..services.telegram import Bot, TelegramError, esc

log = logging.getLogger(__name__)

POLL_SECONDS = 25
ALARMS = ("paused_everything", "project_paused", "limit_paused", "runner_away", "manager_off", "account_signed_out", "account_used_up")
FLOW_KINDS = ("train.landed", "train.failed", "manager.told_of_standstill")
PER_TICK = 8  # pushes of one kind per tick at most; the rest says how many more
KEEP = 300  # sent request ids remembered


class TelegramWatcher:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], runs, interval: float, client: httpx.AsyncClient | None = None):
        self._sm = sessionmaker
        self._runs = runs
        self._interval = interval
        self.client = client or httpx.AsyncClient()
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._poll_loop(), name="telegram-poll"), asyncio.create_task(self._tick_loop(), name="telegram-tick")]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.client.aclose()

    def wake(self) -> None:
        """The settings changed: poll with the new token and send the status now."""
        self._wake.set()

    async def _bot(self, s: AsyncSession) -> Bot | None:
        value = await tg.token(s)
        return Bot(value, self.client) if value else None

    # --- polling ------------------------------------------------------------------------------

    async def _poll_loop(self) -> None:
        offset: int | None = None
        while True:
            try:
                async with self._sm() as s:
                    bot = await self._bot(s)
                    if offset is None:
                        offset = (await tg.state(s)).get("offset")
                if bot is None:
                    await self._sleep(15)
                    continue
                updates = await bot.call("getUpdates", wait=POLL_SECONDS + 10, timeout=POLL_SECONDS, offset=offset, allowed_updates=["message", "callback_query"])
                for update in updates:
                    offset = update["update_id"] + 1
                    try:
                        await self.handle(update)
                    except Exception:
                        log.exception("Telegram update failed")
                if updates:
                    async with self._lock, self._sm() as s:
                        st = await tg.state(s)
                        st["offset"] = offset
                        await tg.save_state(s, st)
            except asyncio.CancelledError:
                raise
            except TelegramError as exc:
                if exc.code == 409:  # a webhook is set: polling needs it gone
                    async with self._sm() as s:
                        if bot := await self._bot(s):
                            await bot.call("deleteWebhook")
                    continue
                log.warning("Telegram polling: %s", exc)
                await self._sleep(60 if exc.code == 401 else 10)
            except Exception:
                log.exception("Telegram polling failed")
                await self._sleep(10)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except TimeoutError:
            pass
        self._wake.clear()

    async def handle(self, update: dict) -> None:
        async with self._lock, self._sm() as s:
            bot = await self._bot(s)
            if bot is None:
                return
            linked = await tg.link(s)
            if query := update.get("callback_query"):
                if linked and query.get("from", {}).get("id") == linked["tg_user_id"]:
                    await self._button(s, bot, query)
                else:
                    await bot.call("answerCallbackQuery", callback_query_id=query["id"])
                return
            message = update.get("message") or {}
            sender, chat, text = message.get("from") or {}, message.get("chat") or {}, (message.get("text") or "").strip()
            if not sender or chat.get("type") != "private":
                return
            if linked is None:
                if name := await tg.try_code(s, text, chat["id"], sender):
                    await self._send(bot, chat["id"], f"Linked to <b>{esc(name)}</b> in PlainBoard. The pinned message shows the status; requests come as messages.")
                    await self._begin(s)
                    await self._status(s, bot, force=True, anew=True)
                elif text.startswith("/start"):
                    await self._send(bot, chat["id"], "Send the code PlainBoard shows under Settings → Telegram.")
                return
            if sender.get("id") != linked["tg_user_id"]:
                return  # only the linked admin
            replied = (message.get("reply_to_message") or {}).get("message_id")
            st = await tg.state(s)
            asked = {v: int(k) for k, v in st.get("open", {}).items()}
            if replied in asked and text:
                await self._answer(s, bot, asked[replied], None, text)
            elif text.startswith(("/status", "/start")):
                await self._status(s, bot, force=True, anew=True)
            else:
                await self._send(bot, linked["chat_id"], "Reply to a request to answer it, or use its buttons. /status sends the status anew.")

    async def _button(self, s: AsyncSession, bot: Bot, query: dict) -> None:
        data = query.get("data") or ""
        note = ""
        if data == "r":
            await self._status(s, bot, force=True)
            note = "Updated"
        elif data.startswith("a:"):
            _, decision_id, option = data.split(":")
            note = await self._answer(s, bot, int(decision_id), None if option == "-1" else int(option), "")
        await bot.call("answerCallbackQuery", callback_query_id=query["id"], text=note or None)

    async def _answer(self, s: AsyncSession, bot: Bot, decision_id: int, option: int | None, text: str) -> str:
        """The admin answers a request in Telegram: the same way as in the web UI."""
        decision = await s.get(Decision, decision_id)
        linked = await tg.link(s)
        if decision is None:
            return "Not found"
        if decision.status == DecisionStatus.OPEN:
            user = await s.get(User, linked["user_id"]) if linked else None
            author = await user_service.author(s, user, decision.project_id)
            try:
                await decision_service.respond(s, self._runs, decision, option_index=option, text=text, author=author)
            except ServiceError as exc:
                return str(exc)[:190]
        await self._close(s, bot, decision, by_telegram=True)
        return "Sent" if decision.status == DecisionStatus.ANSWERED else "Already closed"

    # --- ticks --------------------------------------------------------------------------------

    async def _tick_loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Telegram tick failed")
            await self._sleep(self._interval)

    async def tick(self) -> None:
        async with self._lock, self._sm() as s:
            bot = await self._bot(s)
            if bot is None or await tg.link(s) is None:
                return
            await self._status(s, bot)
            await self._requests(s, bot)
            await self._closed(s, bot)
            await self._flow(s, bot)
            await self._failed_runs(s, bot)
            await self._alarms(s, bot)

    async def _begin(self, s: AsyncSession) -> None:
        """Just linked: from now on. What happened before is in the status, not in a flood of pushes."""
        st = {k: v for k, v in (await tg.state(s)).items() if k in ("bot", "offset")}
        st["since"] = utcnow().isoformat()
        st["flow"] = await s.scalar(select(func.max(FlowEvent.id))) or 0
        out = await health_service.check(s, self._runs.runners, None)
        st["alarms"] = {_key(i): health_service.describe(i) for i in out.issues if i.code in ALARMS}
        await tg.save_state(s, st)

    async def _send(self, bot: Bot, chat_id: int, text: str, keyboard: dict | None = None, quiet: bool = False) -> int:
        sent = await bot.call(
            "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", link_preview_options={"is_disabled": True}, reply_markup=keyboard,
            disable_notification=quiet or None,
        )  # fmt: skip
        return sent["message_id"]

    async def _status(self, s: AsyncSession, bot: Bot, *, force: bool = False, anew: bool = False) -> None:
        linked = await tg.link(s)
        st = await tg.state(s)
        app = await tg.app_url(s)
        if st.get("menu", "") != app:  # the Mini App behind the chat's menu button (#26), or the plain commands again
            button = {"type": "web_app", "text": "PlainBoard", "web_app": {"url": app}} if app else {"type": "default"}
            try:
                await bot.call("setChatMenuButton", chat_id=linked["chat_id"], menu_button=button)
                st["menu"] = app
                await tg.save_state(s, st)
                force = True  # the status's buttons change with it
            except TelegramError as exc:
                log.info("Telegram: menu button not set: %s", exc)
        body = await tg.status_body(s, self._runs.runners)
        if not force and body == st.get("body") and st.get("status_id"):
            return
        text = await tg.status_text(s, body)
        message_id = None if anew else st.get("status_id")
        if message_id:
            try:
                await bot.call("editMessageText", chat_id=linked["chat_id"], message_id=message_id, text=text, parse_mode="HTML",
                               link_preview_options={"is_disabled": True}, reply_markup=await tg.keyboard(s))  # fmt: skip
            except TelegramError as exc:
                if "not modified" not in str(exc):
                    message_id = None  # deleted, or too old to edit: a new one
        if not message_id:
            message_id = await self._send(bot, linked["chat_id"], text, await tg.keyboard(s), quiet=True)
            try:
                await bot.call("pinChatMessage", chat_id=linked["chat_id"], message_id=message_id, disable_notification=True)
            except TelegramError as exc:
                log.info("Telegram: could not pin the status: %s", exc)
        st = await tg.state(s)
        st["status_id"], st["body"] = message_id, body
        await tg.save_state(s, st)

    async def _requests(self, s: AsyncSession, bot: Bot) -> None:
        """Each request that became open since the link, once."""
        st = await tg.state(s)
        since = datetime.fromisoformat(st["since"]) if st.get("since") else utcnow()
        asked: list[int] = st.get("asked", [])
        q = select(Decision).where(Decision.status == DecisionStatus.OPEN, Decision.created_at >= since).order_by(Decision.id)
        new = [d for d in await s.scalars(q) if d.id not in asked][:PER_TICK]
        if not new:
            return
        chat_id = (await tg.link(s))["chat_id"]
        opened = dict(st.get("open", {}))
        for decision in new:
            text, keyboard, pictures = await tg.request_message(s, decision)
            await self._photos(bot, chat_id, pictures)
            opened[str(decision.id)] = await self._send(bot, chat_id, text, keyboard)
            asked.append(decision.id)
        st = await tg.state(s)
        st["asked"], st["open"] = asked[-KEEP:], opened
        await tg.save_state(s, st)

    async def _photos(self, bot: Bot, chat_id: int, pictures) -> None:
        files = {f"f{i}": f for i, a in enumerate(pictures) if (f := tg.photo_file(a))}
        if not files:
            return
        try:
            if len(files) == 1:
                (data,) = files.values()
                await bot.call("sendPhoto", files={"photo": data}, chat_id=str(chat_id), disable_notification="true")
            else:
                media = [{"type": "photo", "media": f"attach://{name}"} for name in files]
                await bot.call("sendMediaGroup", files=files, chat_id=str(chat_id), media=media, disable_notification="true")
        except TelegramError as exc:
            log.info("Telegram: pictures not sent: %s", exc)

    async def _closed(self, s: AsyncSession, bot: Bot) -> None:
        """Requests answered or withdrawn elsewhere: their message says so, the buttons go."""
        st = await tg.state(s)
        for decision_id in list(st.get("open", {})):
            decision = await s.get(Decision, int(decision_id))
            if decision is None or decision.status != DecisionStatus.OPEN:
                await self._close(s, bot, decision, by_telegram=False, decision_id=int(decision_id))

    async def _close(self, s: AsyncSession, bot: Bot, decision: Decision | None, *, by_telegram: bool, decision_id: int | None = None) -> None:
        st = await tg.state(s)
        key = str(decision.id if decision else decision_id)
        message_id = st.get("open", {}).get(key)
        if message_id is None:
            return
        if decision is not None:
            text, _, _ = await tg.request_message(s, decision)
            try:
                await bot.call("editMessageText", chat_id=(await tg.link(s))["chat_id"], message_id=message_id, parse_mode="HTML",
                               text=tg.cut(text.rsplit("\n\n", 1)[0] + "\n\n" + tg.outcome(decision, by_telegram), tg.TEXT_LIMIT), link_preview_options={"is_disabled": True})  # fmt: skip
            except TelegramError as exc:
                log.info("Telegram: request message not updated: %s", exc)
        st = await tg.state(s)
        st.get("open", {}).pop(key, None)
        await tg.save_state(s, st)

    async def _flow(self, s: AsyncSession, bot: Bot) -> None:
        """Landed tickets, red check runs and standstills: what PlainBoard itself recorded (``flow_log``)."""
        st = await tg.state(s)
        last = st.get("flow", 0)
        top = await s.scalar(select(func.max(FlowEvent.id))) or 0
        if top <= last:
            return
        events = list(await s.scalars(select(FlowEvent).where(FlowEvent.id > last, FlowEvent.id <= top, FlowEvent.kind.in_(FLOW_KINDS)).order_by(FlowEvent.id)))
        chat_id = (await tg.link(s))["chat_id"]
        for event in events[:PER_TICK]:
            if text := await _flow_text(s, event):
                await self._send(bot, chat_id, text)
        if len(events) > PER_TICK:
            await self._send(bot, chat_id, f"… and {len(events) - PER_TICK} more of these.")
        st = await tg.state(s)
        st["flow"] = top
        await tg.save_state(s, st)

    async def _failed_runs(self, s: AsyncSession, bot: Bot) -> None:
        st = await tg.state(s)
        since = datetime.fromisoformat(st.get("runs_at") or st.get("since") or utcnow().isoformat())
        now = utcnow()
        q = (
            select(Run, Agent.name, Project.name)
            .join(Agent, Agent.id == Run.agent_id)
            .join(Project, Project.id == Run.project_id)
            .where(Run.status == RunStatus.FAILED, Run.finished_at > since, Run.finished_at <= now)
            # A turn a usage limit or an overload cut off waits, it did not fail (#5): only the one that gives up is told.
            .where(~Run.limited | Run.error.startswith("limit retries exhausted"))
            .order_by(Run.id)
        )
        failed = (await s.execute(q)).all()
        chat_id = (await tg.link(s))["chat_id"]
        for run, agent, project in failed[:PER_TICK]:
            await self._send(bot, chat_id, f"❌ <b>Turn failed</b> · {esc(project)}: {esc(agent)}\n{esc(tg.cut(run.error or '', 500))}")
        if len(failed) > PER_TICK:
            await self._send(bot, chat_id, f"… and {len(failed) - PER_TICK} more failed turns.")
        st = await tg.state(s)
        st["runs_at"] = now.isoformat()
        await tg.save_state(s, st)

    async def _alarms(self, s: AsyncSession, bot: Bot) -> None:
        """What the health check names that was not there, once it held for two ticks; and when it is over."""
        out = await health_service.check(s, self._runs.runners, None)
        now = {_key(i): health_service.describe(i) for i in out.issues if i.code in ALARMS}
        st = await tg.state(s)
        known: dict[str, str] = st.get("alarms", {})
        pending: list[str] = st.get("pending", [])
        chat_id = (await tg.link(s))["chat_id"]
        for key, text in now.items():
            if key in known:
                continue
            if key in pending:
                await self._send(bot, chat_id, f"⚠️ {esc(text)}")
                known[key] = text
            else:
                pending.append(key)
        for key in [k for k in known if k not in now]:
            await self._send(bot, chat_id, f"✅ Over: {esc(known.pop(key))}")
        st = await tg.state(s)
        st["alarms"], st["pending"] = known, [k for k in pending if k in now and k not in known]
        await tg.save_state(s, st)


def _key(issue) -> str:
    return f"{issue.code}:{issue.project_id or ''}:{issue.account or ''}"


async def _flow_text(s: AsyncSession, event: FlowEvent) -> str:
    project = await s.get(Project, event.project_id)
    where = esc(project.name if project else "")
    data = event.data or {}
    if event.kind == "train.landed":
        tickets = (await s.execute(select(Task.number, Task.title).join(Landing, Landing.task_id == Task.id).where(Landing.train_id == event.train_id).order_by(Task.number))).all()
        names = ", ".join(f"#{n} {esc(t)}" for n, t in tickets) or esc(", ".join(data.get("branches", [])))
        return f"✅ <b>Landed</b> · {where}: {names}"
    if event.kind == "train.failed":
        return f"❌ <b>Check run failed</b> · {where}: {esc(', '.join(data.get('branches', [])))}\n{tg.md(tg.cut(data.get('summary') or '', 600))}"
    if event.kind == "manager.told_of_standstill":
        return f"⏸ <b>Standstill</b> · {where}: nothing moved; the manager was told."
    return ""
