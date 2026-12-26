"""The check of a support agent's new messages before their turn (#319; what is asked and answered: services/support_check.py).

It runs where the turn would start (orchestration/support.py ``_work``): after the batch was gathered and within the
agent's turns at once, so there is one check per turn at most, however many messages came, and the limits of turns
bound the checks as well (a refused request counts like any other). A batch goes in one call; messages the answer left
out are asked once more on their own, at most ``SINGLES``. Messages read along are checked with the first turn that
would read them, never on their own.

Each message is let in or kept out by itself, so a bad one never takes another's question down. What was kept out stays
stored for people, but no turn, recap or tool gets it. The turn starts when a message sent for an answer was let in;
the others are told in the request's ``also_refused``. When none was, the request ends ``refused`` or ``check_failed``
and what was only read along waits, checked, for the next turn.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from plainboard_protocol import CompletionSpec, ToolImage
from sqlalchemy import select

from ..models import Agent, Project, Run, RunStatus, RunTrigger, SupportAgent, SupportFile, SupportMessage, SupportRequest, utcnow
from ..schemas import SupportAlsoRefused
from ..services import agents as agent_service
from ..services import docs_check, support_files
from ..services import settings as settings_service
from ..services import support as support_service
from ..services import support_check as checks
from ..services.support_check import Item
from ..services.util import truncate
from . import question_check
from .question_check import CheckSetup

if TYPE_CHECKING:
    from .run_manager import RunManager

log = logging.getLogger(__name__)


@dataclass
class Outcome:
    """``status``: how the request ends without a turn, "" when its turn starts, with these messages."""

    status: str = ""
    answer: str = ""
    messages: list[int] = field(default_factory=list)
    left_out: int = 0


@dataclass
class _Call:
    """One call to a checking model, for the costs."""

    model: str
    account_key: str | None
    started: object
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    error: str = ""


@dataclass
class _Job:
    """Everything the calls need, read from the database before them."""

    project_id: int
    provider: str
    purpose: str
    setup: CheckSetup
    images: CheckSetup | None  # with Jev: the own model, for what Jev cannot take
    sees_images: bool  # the project's runner passes images on
    earlier: list[str]
    names: set[str]
    calls: list[_Call] = field(default_factory=list)


async def check(runs: RunManager, request_id: int, own: Sequence[int]) -> Outcome | None:
    """None: the agent has no check. ``own``: the messages the request was made for, in case another turn took them."""
    async with runs._sm() as s:
        request = await s.get(SupportRequest, request_id)
        agent = await s.get(SupportAgent, request.support_agent_id) if request else None
        project = await s.get(Project, agent.project_id) if agent else None
        if project is None or not agent.check_mode or not agent.enabled or agent.provider not in support_service.PROVIDERS:
            return None
        messages: list[SupportMessage] = []
        left_out = 0
        if request.conversation:
            new, left_out = await support_service.take_new(s, agent, request.conversation, request.id)
            await s.commit()
            if not new:
                new = list((await s.scalars(select(SupportMessage).where(SupportMessage.id.in_(own)).order_by(SupportMessage.id))).all())
            messages, left_out = support_service.fitting(new, left_out)
        if messages:
            items = [Item(n=n, text=support_service._short(m.text, support_service.LINE), author=m.author, message=m) for n, m in enumerate(messages, 1)]
            rows: dict[int, Sequence[SupportFile]] = {i.n: i.message.files for i in items}
        else:
            files = await support_service.files_of(s, request.id)
            items, rows = [Item(n=1, text=support_files.without_marks(request.question, files))], {1: files}
        todo = [i for i in items if i.message is None or not i.message.checked]
        job = None
        problem = ""
        if todo:
            try:
                job = await _prepare(runs, s, agent, project, request, any(f.kind == "image" and not f.refused for i in todo for f in rows[i.n]))
            except Exception as exc:
                log.exception("Support check of request %s could not start", request_id)
                problem = f"The check could not start: {type(exc).__name__}"
        refusal, fail_open = agent.check_refusal, agent.check_fail_open
        await s.commit()
    if job is not None:
        try:
            await asyncio.to_thread(checks.read_files, todo, {i.n: rows[i.n] for i in todo})
            await _ask(runs, job, todo)
        except Exception as exc:
            log.exception("Support check of request %s failed", request_id)
            problem = f"The check failed: {type(exc).__name__}"
    for item in todo if problem else ():
        item.error, item.verdict = problem, None
    return await _store(runs, request_id, items, todo, job, refusal, fail_open, left_out)


async def _prepare(runs: RunManager, s, agent: SupportAgent, project: Project, request: SupportRequest, images: bool) -> _Job:
    manager = await agent_service.get_manager(s, project.id)
    values = await settings_service.get_all(s)

    async def setup(mode: str) -> CheckSetup:
        return await question_check.setup(
            runs, s, mode=mode, threshold=agent.check_threshold, fail_open=agent.check_fail_open, model=agent.check_model, key_enc=agent.check_key_enc,
            whose="this support agent", provider=agent.provider, manager=manager, where=runs.runners.where(project.id), values=values,
        )  # fmt: skip

    earlier, names = await support_service.earlier_for_check(s, agent, request.conversation, request.id) if request.conversation else ([], set())
    return _Job(
        project_id=project.id, provider=agent.provider, purpose=agent.check_purpose, setup=await setup(agent.check_mode),
        images=await setup("model") if images and agent.check_mode == "jev" else None, sees_images=runs.runners.completion_images(project.id),
        earlier=earlier, names=names,
    )  # fmt: skip


async def _ask(runs: RunManager, job: _Job, items: list[Item]) -> None:
    """Gives every item its verdict or an error."""
    with_images = [i for i in items if i.images]
    if with_images and not job.sees_images:
        for item in with_images:
            item.unread, item.images = item.images[0].name, []
        with_images = []
    if job.setup.mode == "jev":
        parts = [_batch(runs, job, items, job.setup)]
        seen = [replace(i, files=[], unread="", verdict=None) for i in with_images]
        if seen:
            parts.append(_batch(runs, job, seen, job.images))
        await asyncio.gather(*parts)
        for item, image in zip(with_images, seen, strict=True):  # both must let it in
            item.lang = image.lang
            if item.result == checks.PASSED or image.result == checks.REFUSED and item.result != checks.REFUSED:
                if item.result != checks.PASSED or image.result != checks.PASSED or image.verdict.confidence > item.verdict.confidence:
                    item.verdict, item.error = image.verdict, image.error
    else:
        await _batch(runs, job, items, job.setup)


async def _batch(runs: RunManager, job: _Job, items: list[Item], setup: CheckSetup) -> None:
    missing = await _call(runs, job, items, setup)
    if missing and len(items) > 1 and not missing[0].error:  # it answered, but not for each: maybe one message spoiled it
        missing.sort(key=lambda i: (i.message is not None and i.message.asked, i.n), reverse=True)
        await asyncio.gather(*(_call(runs, job, [i], setup) for i in missing[: checks.SINGLES]))
    for item in items:
        if item.verdict is None and not item.error:
            item.error = "The check gave no verdict for this message"


async def _call(runs: RunManager, job: _Job, items: list[Item], setup: CheckSetup) -> list[Item]:
    """One call for these items; returns those without a verdict, with the error when the call itself failed."""
    call = _Call(setup.model, setup.account_key, utcnow())
    try:
        if setup.problem:
            raise docs_check.CheckFailed(setup.problem)
        if setup.mode == "jev":
            data = await docs_check.call_jev(setup.key, checks.jev_body(checks.for_jev(items, job.names), [checks.anonymous(e, job.names) for e in job.earlier], job.purpose))
            job.calls.append(call)
            call.input_tokens, call.output_tokens, call.cost_usd = docs_check.jev_usage(data)
            found = checks.from_jev(data, items, setup.threshold)
        else:
            text = await _complete(runs, job, items, setup, call)
            try:
                found = checks.from_model(text, items, setup.threshold)
            except docs_check.CheckFailed as exc:
                call.error, found = str(exc), {}
    except docs_check.CheckFailed as exc:
        error = str(exc)
    except TimeoutError:
        error = "The check took too long"
    except Exception as exc:
        error = f"The check failed: {truncate(str(exc) or type(exc).__name__, 250)}"
    else:
        for item in items:
            if item.n in found:
                item.verdict, item.lang = found[item.n]
        return [i for i in items if i.verdict is None]
    call.error = error
    log.warning("Support check of project %s failed: %s", job.project_id, error)
    for item in items:
        item.error = error
    return items


async def _complete(runs: RunManager, job: _Job, items: list[Item], setup: CheckSetup, call: _Call) -> str:
    images = []
    for row in (f for i in items for f in i.images):
        data = await asyncio.to_thread(support_files.path(row).read_bytes)
        images.append(ToolImage(media_type="image/webp", data=base64.b64encode(data).decode()))
    only_images = job.setup.mode == "jev"  # Jev has the texts
    spec = CompletionSpec(
        provider=job.provider, model=setup.model, system_prompt=checks.system(job.purpose), prompt=checks.prompt(items, job.earlier, only_images),
        credentials=setup.credentials, images=images,
    )  # fmt: skip
    result = await asyncio.wait_for(runs.runners.of(job.project_id).complete(spec), checks.MODEL_SECONDS)
    call.input_tokens, call.output_tokens, call.cost_usd = result.input_tokens, result.output_tokens, result.cost_usd
    job.calls.append(call)
    return result.text


async def _store(runs: RunManager, request_id: int, items: list[Item], todo: list[Item], job: _Job | None, refusal: str, fail_open: bool, left_out: int) -> Outcome:
    now = utcnow()

    def state(item: Item) -> str:
        if item.message is not None and item.message.checked:
            return item.message.checked
        return checks.UNCHECKED if item.result == checks.FAILED and fail_open else item.result

    async with runs._sm() as s:
        request = await s.get(SupportRequest, request_id)
        if request is None:
            return Outcome(status=support_service.FAILED)
        states = {i.n: state(i) for i in items}
        for item in todo:
            if item.message is not None:
                row = await s.get(SupportMessage, item.message.id)
                if row is not None:
                    row.checked, row.check_error = states[item.n], _error(item)
                    if item.verdict is not None:
                        row.confidence = item.verdict.confidence  # let in too: how close it was
                    if states[item.n] == checks.REFUSED:
                        row.category = item.verdict.category
        asked = [i for i in items if i.message is None or i.message.asked]
        let_in = [i for i in items if states[i.n] in checks.LET_IN]
        kept_out = [i for i in asked if states[i.n] in checks.KEPT_OUT]
        started = [i for i in asked if i in let_in] if asked else let_in
        out = Outcome(messages=[i.message.id for i in let_in if i.message is not None], left_out=left_out)

        failed = [i for i in todo if i.result == checks.FAILED]
        partial = [name for i in todo for name, _, whole in i.files if not whole]
        request.checked = checks.FAILED if failed else checks.PARTIAL if partial else checks.COMPLETE
        request.check_error = _error(failed[-1]) if failed else ""
        request.check_note = truncate("Checked only in part: " + ", ".join(partial), 500) if partial else ""
        main = None
        if started:
            request.confidence = max(i.verdict.confidence if i.verdict is not None else i.message.confidence if i.message is not None else 0.0 for i in started)
            if started[-1].message is not None:
                request.reply_to = started[-1].message.external_id
        else:
            main = (kept_out or items)[-1]
            was_refused = states[main.n] == checks.REFUSED
            out.status = support_service.REFUSED if was_refused else support_service.CHECK_FAILED
            out.answer = checks.told(main, was_refused, refusal)
            if was_refused:
                request.category, request.confidence = (main.verdict.category, main.verdict.confidence) if main.verdict is not None else (main.message.category, main.message.confidence)
            if main.message is not None:
                request.reply_to = main.message.external_id
                request.question = truncate(support_service.batch([i.message for i in kept_out or items], 0), 4000)
                for item in let_in:  # only read along: the next turn reads it
                    if (row := await s.get(SupportMessage, item.message.id)) is not None and row.request_id == request.id:
                        row.request_id = None
        request.also_refused = [
            SupportAlsoRefused(
                message_id=i.message.external_id, status=support_service.REFUSED if states[i.n] == checks.REFUSED else support_service.CHECK_FAILED,
                category=(i.verdict.category if i.verdict is not None else i.message.category) if states[i.n] == checks.REFUSED else "",
                text=checks.told(i, states[i.n] == checks.REFUSED, refusal),
            ).model_dump()
            for i in kept_out
            if i is not main
        ]  # fmt: skip
        if job is not None:
            request.check_model = truncate(", ".join(dict.fromkeys(c.model for c in job.calls)) or job.setup.model, 100)
            request.check_cost_usd = sum(c.cost_usd for c in job.calls)
            manager: Agent = await agent_service.get_manager(s, job.project_id)
            for call in job.calls:
                s.add(
                    Run(
                        project_id=job.project_id, agent_id=manager.id, trigger=RunTrigger.SUPPORT, status=RunStatus.FAILED if call.error else RunStatus.SUCCEEDED, input_text="",
                        usage_details={"provider": job.provider, "model": call.model, "support_agent_id": request.support_agent_id, "check": True},
                        error=truncate(call.error, 500) if call.error else None, input_tokens=call.input_tokens, output_tokens=call.output_tokens, cost_usd=call.cost_usd,
                        account_key=call.account_key, created_at=call.started, started_at=call.started, finished_at=now,
                    )
                )  # fmt: skip
        await s.commit()
    return out


def _error(item: Item) -> str:
    if item.result != checks.FAILED:
        return ""
    return truncate(item.error or f"The file {item.unread} could not be checked", 300)
