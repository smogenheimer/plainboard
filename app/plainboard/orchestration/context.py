"""Context management: session reuse, compression with a cheap model, fresh-session bootstrapping.

Every turn re-reads its whole context, so the context is kept as small as the work allows. A member's
context belongs to a piece of work: an assignment for another ticket starts a new session without the
earlier conversation (``new_topic``). Within a piece of work, and for the manager, turns resume the
provider session (prompt caching, full tool history). When the measured context exceeds the agent's
limit, older messages are summarized with the agent's summary model; the provider session is dropped
and the next turn starts fresh with system prompt + summary + the last few messages verbatim.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from plainboard_protocol import CompletionSpec
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..events import bus
from ..models import Agent, Conversation, Message, Project
from ..schemas import MessageOut
from ..services import agents as agent_service
from ..services import mentions as mention_service
from ..services import notes as notes_service
from ..services import own_notes as own_note_service
from ..services import repositories as repo_service
from ..services import permissions
from ..services import accounts as account_service
from ..services import settings as settings_service
from ..services import todos as todo_service
from ..services import scratchpad as scratchpad_service
from ..services import columns as column_service
from ..services.util import truncate
from . import prompts

log = logging.getLogger(__name__)

CHUNK_CHARS = 200_000
# Compression only pays off once the conversation itself has grown; the fixed base context
# (system prompt, tool definitions, memory) cannot be compressed.
MIN_GROWTH_TOKENS = 4000


def should_compress(context_tokens: int, base_tokens: int, limit: int) -> bool:
    return context_tokens >= limit and context_tokens - base_tokens >= MIN_GROWTH_TOKENS


@dataclass
class Turn:
    system_prompt: str
    prompt: str
    resume_session_id: str | None
    briefing_changes: list[str] = field(default_factory=list)  # sections sent as an update this turn


def workspace_path(project: Project, agent: Agent) -> str:
    root = get_config().workspaces_root
    if project.workspace_path:  # shared folder, e.g. a bind-mounted local project directory
        return f"{root}/{project.workspace_path}"
    return f"{root}/{project.slug}/{agent.slug}"


def estimate_tokens(text: str) -> int:
    return len(text) // 4


def render_message(message: Message) -> str:
    if message.kind == "tool":
        meta = message.meta or {}
        args = truncate(str(meta.get("input", "")), 300)
        result = truncate(str(meta.get("result", "")), 400)
        flag = " (error)" if meta.get("is_error") else ""
        return f"[tool] {meta.get('name', message.content)} {args} -> {result}{flag}"
    inbox = (message.meta or {}).get("inbox")
    prefix = ("[updates] " + " | ".join(inbox) + "\n") if inbox else ""
    return f"{prefix}[{message.role}] {prompts.with_attachments(message.content, (message.meta or {}).get('attachments'))}"


class ContextManager:
    def __init__(self, runners):
        self.runners = runners  # orchestration/runners.Runners: a summary is made on the project's runner

    async def _uncovered(self, session: AsyncSession, conv: Conversation, *, before_id: int | None, text_only: bool) -> list[Message]:
        q = select(Message).where(Message.conversation_id == conv.id, Message.id > conv.summary_until_message_id)
        q = q.where(Message.kind == "text") if text_only else q.where(Message.kind.in_(("text", "tool")))
        if before_id is not None:
            q = q.where(Message.id < before_id)
        return list((await session.scalars(q.order_by(Message.id))).all())

    async def build_turn(
        self, session: AsyncSession, *, project: Project, agent: Agent, conv: Conversation, text: str, message_id: int, scratchpad: str | None = None
    ) -> Turn:
        """``scratchpad``: that of the agent's open assignment. A fresh session (after compression) gets
        it verbatim, so it survives every compression."""
        # The doc sites' agents are hidden: each sees only itself of them.
        team = [a for a in await agent_service.list_for_project(session, project.id) if a.doc_site_id is None or a.id == agent.id]
        pinned = await notes_service.pinned(session, project.id)
        own_notes = await own_note_service.for_agent(session, agent.id)
        workspace = workspace_path(project, agent)
        project_repos = await repo_service.list_for_project(session, project.id)
        repos_by_agent = {a.id: [r.name for r in repo_service.accessible(a, project_repos)] for a in team} if project_repos else None
        secrets = [(s.name, s.description) for s in await permissions.secrets(session, project)]
        people = [(u.username, u.name) for u in await mention_service.people(session, project.id)]
        # The task list is volatile, so it never enters the (cached) system prompt: it goes into the turn,
        # and within a session only when it changed since the agent last saw it.
        todo_items, todo_total = await todo_service.page(session, project.id, agent_id=agent.id, limit=prompts.TODO_PREVIEW)
        todos = prompts.todo_block(todo_items, todo_total)
        board_columns = column_service.briefing_line(await column_service.list_columns(session, project.id), column_service.status_names(project)) if agent.is_manager else ""

        def sections() -> dict[str, str]:
            if agent.supervisor:
                return prompts.supervisor_sections(agent, conv.summary)
            return prompts.system_prompt_sections(
                project,
                agent,
                team,
                pinned,
                workspace,
                memory=conv.summary,
                my_repos=repo_service.accessible(agent, project_repos),
                project_repos=project_repos,
                repos_by_agent=repos_by_agent,
                secrets=secrets,
                own_notes=own_notes,
                people=people,
                board_columns=board_columns,
            )

        if conv.provider_session_id and not conv.system_prompt:
            # Session from before prompts were frozen: adopt the current briefing and keep the session.
            current = sections()
            conv.system_prompt, conv.prompt_sections, conv.session_sections = prompts.join_sections(current), current, current
            await session.commit()
        if conv.provider_session_id and conv.system_prompt:
            # Keep the frozen system prompt (prompt cache stays valid); send only what changed.
            current = sections()
            update, changed = prompts.briefing_update(conv.prompt_sections or {}, current)
            todo_note = ""
            if todos != (conv.todos_shown or ""):
                todo_note, conv.todos_shown = todos or prompts.TODOS_CLEARED, todos
            if changed:
                conv.prompt_sections = current
            if changed or todo_note:
                await session.commit()
            prompt = "\n\n".join(part for part in (update, todo_note, text) if part)
            return Turn(conv.system_prompt, prompt, conv.provider_session_id, changed)

        uncovered = await self._uncovered(session, conv, before_id=message_id, text_only=True)
        if len(uncovered) > agent.keep_recent_messages:
            await self.compress(session, agent, conv, before_id=message_id)
            uncovered = await self._uncovered(session, conv, before_id=message_id, text_only=True)
        recent = [(m.role, prompts.with_attachments(m.content, (m.meta or {}).get("attachments"))) for m in uncovered[-agent.keep_recent_messages :]] if agent.keep_recent_messages else []
        # New session (first turn or after compression): fresh briefing with the current state.
        current = sections()
        conv.system_prompt = prompts.join_sections(current)
        conv.prompt_sections = current
        conv.session_sections = current
        conv.todos_shown = todos
        await session.commit()
        head = "\n\n".join(part for part in (scratchpad_service.block(scratchpad), todos, text) if part)
        return Turn(conv.system_prompt, prompts.fresh_session_prompt(recent, head), None)

    @staticmethod
    async def new_topic(session: AsyncSession, conv: Conversation, topic: str, *, before_id: int) -> Message | None:
        """Start a member's next piece of work with a fresh context: nothing is summarized, the earlier
        conversation is simply not carried along. What must outlive it is in the member's own notes, the
        project notes, the ticket and the repository. Returns the marker for the chat, if there was a
        session to end."""
        marker = None
        if conv.provider_session_id or conv.summary:
            marker = Message(conversation_id=conv.id, role="system", kind="summary", content="", meta={"tokens_before": conv.context_tokens, "fresh": True})
            session.add(marker)
            conv.compressions += 1
        last = await session.scalar(select(func.max(Message.id)).where(Message.conversation_id == conv.id, Message.id < before_id))
        conv.provider_session_id, conv.summary, conv.context_tokens = None, None, 0
        conv.summary_until_message_id = max(conv.summary_until_message_id, last or 0)
        conv.session_topic = topic
        await session.commit()
        return marker

    async def maybe_compress(self, session: AsyncSession, agent: Agent, conv: Conversation) -> bool:
        if not should_compress(conv.context_tokens, conv.session_base_tokens, agent.context_limit_tokens):
            return False
        return await self.compress(session, agent, conv)

    @staticmethod
    def provider_compacted(conv: Conversation, tokens_before: int) -> Message:
        """Record a compaction done by the provider itself. The session continues, but briefing
        updates from it may be lost: the next turn re-sends what differs from the frozen prompt."""
        conv.prompt_sections = conv.session_sections
        conv.todos_shown = None
        conv.compressions += 1
        return Message(conversation_id=conv.id, role="system", kind="summary", content="", meta={"tokens_before": tokens_before, "provider": True})

    async def compress(self, session: AsyncSession, agent: Agent, conv: Conversation, *, before_id: int | None = None) -> bool:
        """Summarize everything except the last ``keep_recent_messages`` text messages and drop the session."""
        messages = await self._uncovered(session, conv, before_id=before_id, text_only=False)
        texts = [m for m in messages if m.kind == "text"]
        keep = agent.keep_recent_messages
        cutoff = texts[-keep].id if keep and len(texts) > keep else None
        to_summarize = [m for m in messages if cutoff is None or m.id < cutoff]
        if not to_summarize:
            conv.provider_session_id = None
            await session.commit()
            return False

        values = await settings_service.get_all(session)
        account = await account_service.pick(session, agent.provider, agent, conv, model=agent.summary_model, where=self.runners.where(agent.project_id))
        if account is None and (why := await account_service.shut_out(session, agent.provider, agent)):
            raise RuntimeError(why)
        credentials = settings_service.credentials(values, account=account_service.fields(account))
        summary = conv.summary
        cost = 0.0
        tokens_in = tokens_out = 0
        for chunk in self._chunks([render_message(m) for m in to_summarize]):
            result = await self.runners.of(agent.project_id).complete(
                CompletionSpec(
                    provider=agent.provider,
                    model=agent.summary_model,
                    system_prompt=prompts.SUMMARY_SYSTEM,
                    prompt=prompts.summary_prompt(summary, chunk),
                    credentials=credentials,
                    effort=agent.summary_effort or values["default_summary_effort"] or None,
                )
            )
            summary = result.text.strip()
            cost += result.cost_usd
            tokens_in += result.input_tokens
            tokens_out += result.output_tokens

        tokens_before = conv.context_tokens
        recent_chars = sum(min(len(m.content), prompts.RECENT_MESSAGE_CHARS) for m in texts[-keep:]) if keep else 0
        conv.summary = summary
        conv.summary_until_message_id = to_summarize[-1].id
        conv.provider_session_id = None
        conv.compressions += 1
        conv.context_tokens = estimate_tokens(summary or "") + recent_chars // 4
        conv.total_cost_usd += cost
        conv.total_input_tokens += tokens_in
        conv.total_output_tokens += tokens_out
        marker = Message(
            conversation_id=conv.id,
            role="system",
            kind="summary",
            content=summary or "",
            meta={"tokens_before": tokens_before, "covered_until": conv.summary_until_message_id, "model": agent.summary_model},
        )
        session.add(marker)
        await session.commit()
        bus.publish(agent.project_id, "message.created", MessageOut.model_validate(marker))
        await agent_service.publish(session, agent)
        log.info("Compressed conversation of agent %s (%s tokens before)", agent.id, tokens_before)
        return True

    @staticmethod
    def _chunks(lines: list[str]) -> list[str]:
        chunks, current, size = [], [], 0
        for line in lines:
            if current and size + len(line) > CHUNK_CHARS:
                chunks.append("\n".join(current))
                current, size = [], 0
            current.append(line[:CHUNK_CHARS])
            size += len(line)
        if current:
            chunks.append("\n".join(current))
        return chunks
