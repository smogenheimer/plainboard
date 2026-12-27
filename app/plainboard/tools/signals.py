"""The manager's signal tools (#227, services/signals.py): keys for scripts, the inbox grouped and filtered, one
signal in full, and handling many at once. Answers are counts and short lines, never texts unless asked for."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from ..models import utcnow
from ..services import board as board_service
from ..services import settings as settings_service
from ..services import signals as signal_service
from ..services.timing import duration
from ..services.util import truncate
from .registry import MANAGER, ToolContext, ToolError, tool

Severity = Literal["info", "warn", "error"]


class SignalFilterArgs(BaseModel):
    ids: list[int] | None = Field(default=None, max_length=500, description="These signals (else all that match the rest)")
    status: Literal["new", "read"] | None = None
    category: str | None = Field(default=None, max_length=80, description='"" = without one')
    source: str | None = Field(default=None, max_length=200)
    severity: str | None = Field(default=None, pattern="^(info|warn|error)\\+?$", description="e.g. warn+ = warn and error")
    query: str | None = Field(default=None, max_length=200, description="Words in title or text")
    hours: int | None = Field(default=None, ge=1, le=24 * 365, description="Came last within this many hours")
    before_hours: int | None = Field(default=None, ge=1, le=24 * 365, description="Came last longer ago than this")

    def to_filter(self) -> signal_service.Filter:
        now = utcnow()
        return signal_service.Filter(
            ids=self.ids, status=self.status or "", category=self.category, source=self.source, severity=self.severity or "", query=self.query or "",
            since=now - timedelta(hours=self.hours) if self.hours else None, until=now - timedelta(hours=self.before_hours) if self.before_hours else None,
        )  # fmt: skip


def _ago(at: datetime) -> str:
    return duration(max(0.0, (utcnow() - at).total_seconds()))


class ListSignalsArgs(SignalFilterArgs):
    group_by: Literal["category", "source", "severity", "status", "dedupe", "title"] | None = Field(default=None, description="Counts per value instead of signals")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=30, ge=1, le=100)


@tool("list_signals", "The project's signal inbox, newest first: compact lines or, with group_by, counts. Filters combine.", ListSignalsArgs, roles=(MANAGER,))
async def list_signals(ctx: ToolContext, args: ListSignalsArgs) -> str:
    f = args.to_filter()
    if args.group_by:
        rows, values = await signal_service.grouped(ctx.session, ctx.project.id, f, args.group_by, args.limit)
        if not rows:
            return "No signal matches."
        lines = [f"- {truncate(v, 100) or '(none)'}: {n} signals, {times}× in all, last {_ago(at)} ago" for v, n, times, at in rows]
        more = f"\n(+{values - len(rows)} more values)" if values > len(rows) else ""
        return f"Signals by {args.group_by}:\n" + "\n".join(lines) + more
    found, total = await signal_service.listing(ctx.session, ctx.project.id, f, args.offset, args.limit)
    if not found:
        return "No signal matches." if total == 0 else f"No more: {total} match."
    files = await signal_service.file_counts(ctx.session, [s.id for s in found])
    lines = []
    for s in found:
        extra = "".join((f", {s.count}×" if s.count > 1 else "", f", {files[s.id]} files" if files.get(s.id) else "", ", new" if s.status == "new" else ""))
        lines.append(f"- {s.id} [{s.severity}] {truncate(s.title, 100)} ({s.source or '?'}{'/' + s.category if s.category else ''}, {_ago(s.last_at)} ago{extra})")
    end = args.offset + len(found)
    more = f"\n({end} of {total}; offset={end} for more)" if total > end else ""
    return "\n".join(lines) + more


class GetSignalArgs(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=5)


@tool("get_signal", "Signals in full: text and files (paths). Marks them read.", GetSignalArgs, roles=(MANAGER,))
async def get_signal(ctx: ToolContext, args: GetSignalArgs) -> str:
    parts = []
    for signal_id in args.ids:
        s = await signal_service.get(ctx.session, ctx.project.id, signal_id)
        head = f"Signal {s.id} [{s.severity}] {s.title}\nfrom {s.source or '?'}{', category ' + s.category if s.category else ''}, first {_ago(s.created_at)} ago"
        if s.count > 1:
            head += f", {s.count}× (last {_ago(s.last_at)} ago)"
        if s.dedupe_key:
            head += f", dedupe_key {s.dedupe_key}"
        files = await signal_service.files(ctx.session, [s.id])
        listed = "\n".join(f"- {a.filename} ({a.size} bytes): {board_service.runner_path(a)}" for a in files)
        parts.append(head + (f"\n\n{s.body.strip()}" if s.body.strip() else "") + (f"\n\nFiles:\n{listed}" if listed else ""))
        await signal_service.mark_read(ctx.session, s)
    return "\n\n---\n\n".join(parts)


class UpdateSignalsArgs(SignalFilterArgs):
    set_category: str | None = Field(default=None, max_length=80, description="Give them this category")
    read: bool = Field(default=False, description="Mark them read")


@tool("update_signals", "Set the category of many signals (ids or filter) or mark them read. Answers counts.", UpdateSignalsArgs, roles=(MANAGER,))
async def update_signals(ctx: ToolContext, args: UpdateSignalsArgs) -> str:
    if args.set_category is None and not args.read:
        raise ToolError("Give set_category or read=true.")
    f = args.to_filter()
    done = []
    if args.set_category is not None:
        done.append(f"category set on {await signal_service.set_category(ctx.session, ctx.project.id, f, args.set_category)}")
    if args.read:
        done.append(f"{await signal_service.set_read(ctx.session, ctx.project.id, f)} marked read")
    return "Signals: " + ", ".join(done) + "."


@tool("close_signals", "Done with signals (ids or filter): seen and nothing to do, or dismissed. Deletes them with their files.", SignalFilterArgs, roles=(MANAGER,))
async def close_signals(ctx: ToolContext, args: SignalFilterArgs) -> str:
    if args.ids is None and not args.model_dump(exclude_unset=True, exclude={"ids"}):
        raise ToolError("Give ids or a filter (to close all: status, or hours=8760).")
    n = await signal_service.dismiss(ctx.session, ctx.project.id, args.to_filter())
    left = sum((await signal_service.open_counts(ctx.session, ctx.project.id)).values())
    return f"Closed {n} signals; {left} open."


class SignalTicketArgs(SignalFilterArgs):
    title: str | None = Field(default=None, max_length=300, description="Default: the signal's title")
    description: str | None = Field(default=None, description="Above the signals' texts")
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    labels: list[str] = Field(default_factory=list)
    ticket_status: Literal["backlog", "todo"] = "backlog"
    ticket_number: int | None = Field(default=None, description="Add them to this ticket instead (as a comment)")


@tool("signal_to_ticket", "Make one ticket of signals (ids or filter): their texts and files go there, they are deleted.", SignalTicketArgs, roles=(MANAGER,))
async def signal_to_ticket(ctx: ToolContext, args: SignalTicketArgs) -> str:
    if args.ids is None and not args.model_dump(exclude_unset=True, include=set(SignalFilterArgs.model_fields) - {"ids"}):
        raise ToolError("Give ids or a filter.")
    task, n, files = await signal_service.to_ticket(
        ctx.session, ctx.project.id, args.to_filter(), title=args.title or "", description=args.description or "", priority=args.priority, labels=args.labels,
        status=args.ticket_status, ticket_number=args.ticket_number, by_agent_id=ctx.agent.id,
    )  # fmt: skip
    where = "added to" if args.ticket_number else "made"
    return f"#{task.number} {where} from {n} signals ({files} files moved); they left the inbox."


class SignalKeysArgs(BaseModel):
    create: str | None = Field(default=None, max_length=200, description="Make a key with this name (the source its signals show; shown once)")
    days: int | None = Field(default=None, ge=1, le=3650, description="It expires after this many days; none: until revoked")
    revoke: str | None = Field(default=None, description="Revoke the key with this id or name")


def _key_line(k) -> str:  # noqa: ANN001
    return (
        f"- {k.id} {k.name or '(no name)'} …{k.hint}" + (f", expires {k.expires_at:%Y-%m-%d}" if k.expires_at else "")
        + (f", last used {_ago(k.last_used_at)} ago" if k.last_used_at else ", never used")
    )  # fmt: skip


def usage(origin: str) -> str:
    """How a script sends a signal: robust, so the job it runs in never breaks or hangs because of it."""
    url = f"{origin or '<PlainBoard address>'}/api/v1/signals"
    return (
        f"Send: POST {url}, header Authorization: Bearer <key>; JSON {{title, text (Markdown), severity info|warn|error, category, source, dedupe_key}} "
        f"or multipart with the same fields and up to {signal_service.MAX_FILES} files (file=@...). The same dedupe_key while the signal is open counts up. "
        f"Limits per key: {signal_service.RATE}/min, {signal_service.DAILY}/day. Answer {{id, deduplicated, count}}.\n"
        "In a script, never let sending break or hang the job (short timeout, failure ignored, no endless retries):\n"
        f'curl -sS --max-time 10 --retry 2 --retry-delay 5 -H "Authorization: Bearer $PLAINBOARD_SIGNAL_KEY" '
        f'-F title="Nightly comparison: 3 deviations" -F severity=warn -F category=comparison -F dedupe_key=nightly-comparison '
        f'-F "text=<summary.md" -F file=@report.log {url} >/dev/null || true'
    )


@tool("signal_keys", "Keys for scripts that send signals to this project's inbox (POST /api/v1/signals): list, create (shows how to send) or revoke.", SignalKeysArgs, roles=(MANAGER,))
async def signal_keys(ctx: ToolContext, args: SignalKeysArgs) -> str:
    done = ""
    if args.revoke:
        key = await signal_service.find_key(ctx.session, ctx.project.id, args.revoke)
        await signal_service.revoke_key(ctx.session, ctx.project.id, key.id)
        done = f"Revoked key {key.name or key.id}.\n"
    if args.create:
        expires = utcnow() + timedelta(days=args.days) if args.days else None
        _, secret = await signal_service.create_key(ctx.session, ctx.project.id, args.create, expires, ctx.agent.name)
        origin = await settings_service.get(ctx.session, "public_origin") or ""
        done += f"Key {args.create!r}: {secret}\nShown only now: put it into a project secret or onto the target system, never into git.\n{usage(origin)}\n"
    keys = await signal_service.keys(ctx.session, ctx.project.id)
    return done + ("Signal keys:\n" + "\n".join(_key_line(k) for k in keys) if keys else "No signal keys.")


class SignalRulesArgs(BaseModel):
    action: Literal["dismiss", "category", "quiet"] | None = Field(default=None, description="Add a rule for new signals: drop them, give them a category (value), or no note to you")
    value: str | None = Field(default=None, max_length=80, description="The category, for action category")
    source: str | None = Field(default=None, max_length=200, description="Matches this source")
    category: str | None = Field(default=None, max_length=80, description="Matches this category")
    severity: Severity | None = None
    title_contains: str | None = Field(default=None, max_length=200)
    delete: int | None = Field(default=None, description="Delete the rule with this id")


@tool("signal_rules", "Rules for incoming signals, applied without a model in their order: list, add or delete.", SignalRulesArgs, roles=(MANAGER,))
async def signal_rules(ctx: ToolContext, args: SignalRulesArgs) -> str:
    done = ""
    if args.delete is not None:
        await signal_service.delete_rule(ctx.session, ctx.project.id, args.delete)
        done = f"Deleted rule {args.delete}.\n"
    if args.action:
        rule = await signal_service.add_rule(
            ctx.session, ctx.project.id, args.action, value=args.value or "", source=args.source or "", category=args.category or "", severity=args.severity or "",
            title_contains=args.title_contains or "", created_by=ctx.agent.name,
        )  # fmt: skip
        done += f"Added rule {rule.id}.\n"
    rules = await signal_service.rules(ctx.session, ctx.project.id)
    return done + ("Rules (in this order):\n" + "\n".join(signal_service.rule_line(r) for r in rules) if rules else "No rules.")
