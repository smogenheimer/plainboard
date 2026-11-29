"""Telegram (#23-#25): PlainBoard on the admin's phone. A bot, one linked account, nothing reachable from outside.

The bot talks only to the admin who linked it (a one-time code from the settings); every other Telegram user is
ignored. What it shows is read from the database, the same as the board: one pinned status message that is edited,
not resent, and one notifying message per request, alarm, landing and failure. Answers go through the same service
as the web UI (``decisions.respond``). The watcher that polls lives in ``orchestration/telegram.py``; this holds
the Bot API client, the settings and the texts. Telegram's HTML subset only (b i u s code pre a blockquote).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import secrets
from urllib.parse import parse_qsl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Attachment, Decision, DecisionKind, DecisionStatus, Project, Run, RunStatus, Task, User, utcnow
from . import board as board_service
from . import health as health_service
from . import limits as limits_service
from . import settings as settings_service
from .errors import ServiceError

API = "https://api.telegram.org"
CODE_MINUTES = 15
CODE_TRIES = 5  # wrong codes before the code is void: a guess must come from the settings page
TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024
PHOTO_LIMIT = 10  # a media group holds up to ten
PHOTO_BYTES = 10 * 1024 * 1024
IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")
TITLES = {DecisionKind.DECISION: "Decision", DecisionKind.REVIEW: "Review", DecisionKind.ACTION: "For you to do"}


class TelegramError(Exception):
    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


class Bot:
    """The Bot API, as far as PlainBoard uses it."""

    def __init__(self, token: str, client: httpx.AsyncClient):
        self._token = token
        self._client = client

    async def call(self, method: str, wait: float = 30, files: dict[str, tuple[str, bytes, str]] | None = None, **params: Any) -> Any:
        """``wait``: seconds for the HTTP call (``timeout`` is getUpdates' own parameter)."""
        url = f"{API}/bot{self._token}/{method}"
        try:
            if files:
                data = {k: v if isinstance(v, str) else json.dumps(v) for k, v in params.items() if v is not None}
                resp = await self._client.post(url, data=data, files=files, timeout=wait)
            else:
                resp = await self._client.post(url, json={k: v for k, v in params.items() if v is not None}, timeout=wait)
        except httpx.HTTPError as exc:
            raise TelegramError(f"Telegram not reachable: {type(exc).__name__}") from None
        try:
            body = resp.json()
        except ValueError:
            raise TelegramError(f"Telegram answered {resp.status_code}", resp.status_code) from None
        if not body.get("ok"):
            raise TelegramError(str(body.get("description") or resp.status_code)[:300], int(body.get("error_code") or resp.status_code))
        return body.get("result")


# --- settings ---------------------------------------------------------------------------------


async def token(session: AsyncSession) -> str | None:
    return await settings_service.get(session, "telegram_bot_token")


async def link(session: AsyncSession) -> dict | None:
    """The linked account: PlainBoard user id, Telegram chat and user id, and the names."""
    return await settings_service.get(session, "telegram_link")


async def state(session: AsyncSession) -> dict:
    return dict(await settings_service.get(session, "telegram_state") or {})


async def save_state(session: AsyncSession, value: dict) -> None:
    await settings_service.update(session, {"telegram_state": value}, managed=True)


async def set_token(session: AsyncSession, client: httpx.AsyncClient, value: str) -> dict:
    """Store the bot's token after Telegram confirmed it; "" removes the bot and its link."""
    value = value.strip()
    if not value:
        await settings_service.update(session, {"telegram_bot_token": None, "telegram_link": None, "telegram_code": None, "telegram_state": None}, managed=True)
        return {}
    try:
        me = await Bot(value, client).call("getMe", wait=15)
    except TelegramError as exc:
        raise ServiceError(f"Telegram does not accept this token: {exc}") from None
    changed = value != await token(session)
    values: dict[str, Any] = {"telegram_bot_token": value, "telegram_state": {"bot": me.get("username", "")}}
    if changed:  # another bot: the link was with the old one
        values |= {"telegram_link": None, "telegram_code": None}
    await settings_service.update(session, values, managed=True)
    return me


async def new_code(session: AsyncSession, user: User) -> dict:
    """A one-time code that links the Telegram account it is sent from to this (admin) user."""
    if not await token(session):
        raise ServiceError("Set the bot's token first")
    code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
    expires = utcnow() + timedelta(minutes=CODE_MINUTES)
    await settings_service.update(session, {"telegram_code": {"code": code, "user_id": user.id, "expires": expires.isoformat(), "tries": 0}}, managed=True)
    return {"code": code, "expires_at": expires}


async def try_code(session: AsyncSession, text: str, chat_id: int, tg_user: dict) -> str | None:
    """Link the sender when ``text`` is the open code. Returns the linked user's name, or None."""
    pending = await settings_service.get(session, "telegram_code")
    if not pending or datetime.fromisoformat(pending["expires"]) < utcnow():
        return None
    if text.strip().upper() != pending["code"]:
        pending["tries"] = pending.get("tries", 0) + 1
        await settings_service.update(session, {"telegram_code": pending if pending["tries"] < CODE_TRIES else None}, managed=True)
        return None
    user = await session.get(User, pending["user_id"])
    if user is None or not user.is_admin:
        return None
    name = " ".join(filter(None, [tg_user.get("first_name"), tg_user.get("last_name")])) or tg_user.get("username") or ""
    await settings_service.update(
        session,
        {"telegram_link": {"user_id": user.id, "chat_id": chat_id, "tg_user_id": tg_user["id"], "name": user.name, "tg_name": name, "at": utcnow().isoformat()},
         "telegram_code": None},
        managed=True,
    )  # fmt: skip
    return user.name


async def unlink(session: AsyncSession) -> None:
    keep = {k: v for k, v in (await state(session)).items() if k == "bot"}
    await settings_service.update(session, {"telegram_link": None, "telegram_code": None, "telegram_state": keep}, managed=True)


async def view(session: AsyncSession) -> dict:
    linked = await link(session)
    pending = await settings_service.get(session, "telegram_code")
    return {
        "has_token": bool(await token(session)),
        "bot": (await state(session)).get("bot", ""),
        "linked": {"name": linked["name"], "tg_name": linked.get("tg_name", "")} if linked else None,
        "code_pending": bool(pending and datetime.fromisoformat(pending["expires"]) >= utcnow()),
        "web_url": await settings_service.get(session, "telegram_web_url"),
        "public_url": await settings_service.get(session, "telegram_public_url"),
    }


# --- the Mini App (#26) ------------------------------------------------------------------------

INIT_DATA_HOURS = 24


async def app_user(session: AsyncSession, init_data: str) -> User:
    """The admin behind a Mini App request: Telegram signs ``initData`` with the bot's token (HMAC-SHA256 with the
    key HMAC("WebAppData", token)); it must be fresh and from the linked account. Anything else is refused."""
    bot_token, linked = await token(session), await link(session)
    fields = dict(parse_qsl(init_data or "", keep_blank_values=True))
    given = fields.pop("hash", "")
    if not bot_token or not linked or not given:
        raise ServiceError("Not signed in", 401)
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), given):
        raise ServiceError("Not signed in", 401)
    try:
        signed = datetime.fromtimestamp(int(fields.get("auth_date", "0")), UTC)
        tg_user = json.loads(fields.get("user") or "{}")
    except (ValueError, TypeError):
        raise ServiceError("Not signed in", 401) from None
    if datetime.now(UTC) - signed > timedelta(hours=INIT_DATA_HOURS) or tg_user.get("id") != linked["tg_user_id"]:
        raise ServiceError("Not signed in", 401)
    user = await session.get(User, linked["user_id"])
    if user is None or not user.is_admin or not user.enabled:
        raise ServiceError("Not signed in", 401)
    return user


async def app_url(session: AsyncSession) -> str:
    """The Mini App's address, when PlainBoard is reachable over public HTTPS; else "" (no app button)."""
    base = (await settings_service.get(session, "telegram_public_url") or "").rstrip("/")
    return f"{base}/tg" if base.startswith("https://") else ""


async def keyboard(session: AsyncSession) -> dict:
    """The status message's buttons: Refresh, and the Mini App when there is one."""
    row = [{"text": "Refresh", "callback_data": "r"}]
    if url := await app_url(session):
        row.append({"text": "Open app", "web_app": {"url": url}})
    return {"inline_keyboard": [row]}


# --- texts ------------------------------------------------------------------------------------


def esc(text: str | None) -> str:
    return html.escape(text or "", quote=False)


_INLINE = re.compile(
    r"`(?P<code>[^`\n]+)`"
    r"|\[(?P<label>[^\]\n]+)\]\((?P<url>https?://[^)\s]+)\)"
    r"|\*\*(?P<b1>.+?)\*\*|(?<!\w)__(?P<b2>.+?)__(?!\w)"
    r"|~~(?P<s>.+?)~~"
    r"|(?<![\w*])\*(?![\s*])(?P<i1>[^*\n]+?)(?<!\s)\*(?![\w*])|(?<!\w)_(?![\s_])(?P<i2>[^_\n]+?)(?<!\s)_(?!\w)"
)
_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
_RULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")


def _inline(text: str) -> str:
    out, at = [], 0
    for m in _INLINE.finditer(text):
        out.append(esc(text[at : m.start()]))
        at = m.end()
        g = m.groupdict()
        if g["code"] is not None:
            out.append(f"<code>{esc(g['code'])}</code>")
        elif g["url"] is not None:
            out.append(f'<a href="{html.escape(g["url"])}">{_inline(g["label"])}</a>')
        elif (bold := g["b1"] or g["b2"]) is not None:
            out.append(f"<b>{_inline(bold)}</b>")
        elif g["s"] is not None:
            out.append(f"<s>{_inline(g['s'])}</s>")
        else:
            out.append(f"<i>{_inline(g['i1'] or g['i2'])}</i>")
    return "".join(out) + esc(text[at:])


def md(text: str | None) -> str:
    """Markdown as Telegram's HTML subset: bold, italic, strike, code, code blocks and links; headings as bold
    lines, list items and quotes as plain lines; everything else escaped."""
    lines, block = [], None
    for line in (text or "").split("\n"):
        if _FENCE.match(line):
            if block is None:
                block = []
            else:
                lines.append(f"<pre>{esc(chr(10).join(block))}</pre>")
                block = None
        elif block is not None:
            block.append(line)
        elif m := _HEADING.match(line):
            lines.append(f"<b>{_inline(m[1])}</b>")
        elif _RULE.match(line):
            lines.append("")
        elif m := _BULLET.match(line):
            lines.append(f"{m[1]}• {_inline(m[2])}")
        elif m := _QUOTE.match(line):
            lines.append(f"│ {_inline(m[1])}")
        else:
            lines.append(_inline(line))
    if block is not None:  # an unclosed fence runs to the end
        lines.append(f"<pre>{esc(chr(10).join(block))}</pre>")
    return "\n".join(lines)


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


_HTML_TOKEN = re.compile(r"<[^>]+>|&(?:[a-z]+|#[0-9]+|#x[0-9a-f]+);|.", re.DOTALL | re.IGNORECASE)


def _html_size(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def cut_html(text: str, limit: int = TEXT_LIMIT) -> str:
    """Shorten our generated Telegram HTML, keeping whole entities and closing open tags."""
    if _html_size(text) <= limit:
        return text
    out: list[str] = []
    closing: list[str] = []
    remaining = limit - 1  # reserve the ellipsis
    for match in _HTML_TOKEN.finditer(text):
        token = match[0]
        end = ""
        if token.startswith("</"):
            remaining += len(closing.pop())
        elif token.startswith("<"):
            end = "</" + re.match(r"<([a-z]+)", token)[1] + ">"
        cost = _html_size(token) + len(end)
        if cost > remaining:
            break
        out.append(token)
        remaining -= cost
        if end:
            closing.append(end)
    return "".join([*out, "…", *reversed(closing)])


async def web_link(session: AsyncSession, project_id: int | None = None, task_id: int | None = None, label: str = "Open in PlainBoard") -> str:
    base = (await settings_service.get(session, "telegram_web_url") or "").rstrip("/")
    if not base:
        return ""
    query = "&".join(f"{k}={v}" for k, v in (("project", project_id), ("task", task_id)) if v)
    return f'<a href="{html.escape(base + "/" + ("?" + query if query else ""))}">{esc(label)}</a>'


async def _zone(session: AsyncSession) -> ZoneInfo:
    try:
        return ZoneInfo(await settings_service.get(session, "timezone") or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def _local(at: datetime | int | None, zone: ZoneInfo, now: datetime) -> str:
    if at is None:
        return ""
    moment = datetime.fromtimestamp(at, UTC) if isinstance(at, int) else at.replace(tzinfo=UTC)
    local = moment.astimezone(zone)
    return f"{local:%H:%M}" if local.date() == now.astimezone(zone).date() else f"{local:%a %H:%M}"


WINDOWS = {
    "five_hour": "5h",
    "seven_day": "7d",
    "opencode_go_five_hour": "5h",
    "opencode_go_seven_day": "7d",
    "opencode_go_monthly": "30d",
}


BAR_WIDTH = 8


def bar(utilization: float) -> str:
    """A usage limit as a traffic light and a bar, so the status reads at a glance on a phone (#51): green with
    room, yellow from 70 %, red from 90 %."""
    used = min(max(utilization, 0.0), 1.0)
    filled = min(BAR_WIDTH, max(round(used * BAR_WIDTH), 1 if used > 0 else 0))
    light = "🟢" if used < 0.7 else "🟡" if used < 0.9 else "🔴"
    return f"{light} {'▰' * filled}{'▱' * (BAR_WIDTH - filled)}"


async def status_body(session: AsyncSession, runners) -> str:
    """The live status without its time: health, subscriptions, and per project running / for you / later."""
    zone, now = await _zone(session), datetime.now(UTC)
    out = await health_service.check(session, runners, None)
    lines = ["<b>PlainBoard</b>"]
    if out.issues:
        lines += [("⛔ " if i.blocking else "⚠️ ") + esc(health_service.describe(i)) for i in out.issues]
    else:
        lines.append("✅ Nothing is paused, every runner is connected.")
    limits = await limits_service.current(session)
    shown = []
    for account in limits.accounts:
        parts = [
            f"{bar(w.utilization)} {WINDOWS.get(w.name, w.name)}{' ' + esc(w.model) if w.model else ''} {round(w.utilization * 100)}%"
            + (f" · resets {_local(w.resets_at, zone, now)}" if w.resets_at else "")
            for w in account.windows
        ]
        if parts:
            shown += [esc(account.label), *parts]  # a line per window: the bars stand under each other
    if shown:
        lines += ["", "<b>Subscriptions</b>", *shown]
    counts = await per_project(session)
    if counts:
        lines += ["", "<b>Projects</b>"]
        for name, running, asked, later in counts:
            facts = [f"{running} running" if running else "", f"<b>{asked} for you</b>" if asked else "", f"{later} later" if later else ""]
            lines.append(f"{esc(name)}: " + (" · ".join(f for f in facts if f) or "quiet"))
    return "\n".join(lines)


async def per_project(session: AsyncSession) -> list[tuple[str, int, int, int]]:
    projects = list(await session.scalars(select(Project).where(Project.system.is_(False)).order_by(Project.name)))
    running = dict((await session.execute(select(Run.project_id, func.count()).where(Run.status == RunStatus.RUNNING).group_by(Run.project_id))).all())
    asked: dict[int, int] = {}
    later: dict[int, int] = {}
    q = select(Decision.project_id, Decision.status, func.count()).where(Decision.status.in_((DecisionStatus.OPEN, DecisionStatus.ANNOUNCED))).group_by(Decision.project_id, Decision.status)
    for pid, status, count in (await session.execute(q)).all():
        (asked if status == DecisionStatus.OPEN else later)[pid] = count
    return [(p.name, running.get(p.id, 0), asked.get(p.id, 0), later.get(p.id, 0)) for p in projects]


async def status_text(session: AsyncSession, body: str) -> str:
    zone = await _zone(session)
    stamp = datetime.now(UTC).astimezone(zone)
    footer = f"\n\n<i>As of {stamp:%H:%M}</i>"
    return cut_html(body, TEXT_LIMIT - len(footer)) + footer


async def request_message(session: AsyncSession, decision: Decision, *, result: str | None = None) -> tuple[str, dict | None, list[Attachment]]:
    """The text, buttons and current pictures of a request."""
    task = await session.get(Task, decision.task_id)
    project = await session.get(Project, decision.project_id)
    where = f"{esc(project.name if project else '')} #{task.number if task else '?'} {esc(task.title if task else '')}"
    lines = [f"<b>{TITLES.get(decision.kind, 'Request')}</b> · {where}", "", f"<b>{_inline(decision.question)}</b>"]
    if decision.details:
        lines += ["", md(cut(decision.details, 1500))]
    if decision.kind != DecisionKind.ACTION and any(o.get("description") for o in decision.options):  # all of them, or the buttons say it
        lines.append("")
        for i, option in enumerate(decision.options, 1):
            about = f": {md(cut(option['description'], 300))}" if option.get("description") else ""
            lines.append(f"{i}. <b>{esc(option['label'])}</b>{about}")
    if link_ := await web_link(session, decision.project_id, decision.task_id):
        lines += ["", link_]
    footer = result
    if footer is None:
        footer = "<i>Reply to this message to answer or to ask about it.</i>" if decision.kind != DecisionKind.ACTION else "<i>Press Done when it is done; a reply adds a note.</i>"
    footer = "\n\n" + cut_html(footer, 600)
    if decision.kind == DecisionKind.ACTION:
        keyboard = {"inline_keyboard": [[{"text": "Done", "callback_data": f"a:{decision.id}:-1"}]]}
    elif decision.options:
        keyboard = {"inline_keyboard": [[{"text": cut(o["label"], 60), "callback_data": f"a:{decision.id}:{i}"}] for i, o in enumerate(decision.options)]}
    else:
        keyboard = None
    out = await board_service.decision_out(session, decision)  # an open request: the current versions (#21)
    ids = [*out.attachment_ids, *(a for o in out.options for a in o.attachment_ids)]
    found = list(await session.scalars(select(Attachment).where(Attachment.id.in_(ids)))) if ids else []
    order = {i: n for n, i in enumerate(dict.fromkeys(ids))}
    return cut_html("\n".join(lines), TEXT_LIMIT - _html_size(footer)) + footer, keyboard, pictures(sorted(found, key=lambda a: order[a.id]))


def outcome(decision: Decision, by_telegram: bool = False) -> str:
    if decision.status == DecisionStatus.ANSWERED:
        from .decisions import answer_summary

        said = "Done" if decision.kind == DecisionKind.ACTION else answer_summary(decision)
        return f"✅ <b>{esc(said)}</b>" + ("" if by_telegram else " <i>(answered in PlainBoard)</i>")
    if decision.status == DecisionStatus.WITHDRAWN:
        return "<i>Withdrawn: no longer needed.</i>"
    return ""


def pictures(attachments: list[Attachment]) -> list[Attachment]:
    """Those Telegram takes as photos, as many as one group holds."""
    return [a for a in attachments if not a.purged_at and a.content_type in IMAGE_TYPES and a.size <= PHOTO_BYTES][:PHOTO_LIMIT]


def photo_file(attachment: Attachment) -> tuple[str, bytes, str] | None:
    path: Path = board_service.storage_path(attachment)
    try:
        return attachment.filename, path.read_bytes(), attachment.content_type
    except OSError:
        return None


# --- the supervisor's chat (#29) ------------------------------------------------------------------

PROPOSAL_YES = {"ticket": "Create", "comment": "Comment", "answer": "Send", "message": "Send", "pause": "Pause", "resume": "Resume"}


def pieces(text: str, limit: int = TEXT_LIMIT - 200) -> list[str]:
    """A long answer as several messages, cut between paragraphs where it can."""
    out: list[str] = []
    while len(text) > limit:
        at = text.rfind("\n\n", 0, limit)
        at = at if at > limit // 2 else text.rfind("\n", 0, limit)
        at = at if at > 0 else limit
        out.append(text[:at])
        text = text[at:].lstrip("\n")
    return [*out, text] if text.strip() else out


def proposal_message(proposal) -> tuple[str, dict | None]:
    """A proposal of the supervisor with its buttons; a decided one says what became of it, without buttons."""
    head, _, rest = (proposal.summary or "").partition("\n")
    room = 2500
    while True:  # cut the source, never the HTML: escaping can make it longer
        text = f"💡 <b>{esc(cut(head, 300))}</b>" + (f"\n{esc(cut(rest, room))}" if rest else "")
        if len(text) <= TEXT_LIMIT - 300 or room < 100:
            break
        room //= 2
    if proposal.status == "open":
        row = [
            {"text": PROPOSAL_YES.get(proposal.kind, "Yes"), "callback_data": f"p:{proposal.id}:y"},
            {"text": "Change", "callback_data": f"p:{proposal.id}:c"},
            {"text": "No", "callback_data": f"p:{proposal.id}:n"},
        ]
        return text, {"inline_keyboard": [row]}
    mark = {"done": "✅", "failed": "❌"}.get(proposal.status, "✖️")
    return f"{text}\n\n{mark} <i>{esc(proposal.result or proposal.status)}</i>", None
