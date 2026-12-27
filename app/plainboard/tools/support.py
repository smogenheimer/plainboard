"""Support agents (#253, services/support.py): the manager names and instructs them; a support agent's turn asks the
manager. Permissions, limits, the check, webhook and key are set by people of the project only: no tool here touches them."""

from __future__ import annotations

from typing import Annotated, Literal

from plainboard_protocol import ToolCallResult
from pydantic import BaseModel, Field

from ..schemas import SupportAgentConfig
from ..services import support as support_service
from ..services import support_files
from .registry import MANAGER, SUPPORT, ToolContext, ToolError, tool


class AskManagerArgs(BaseModel):
    question: str = Field(min_length=1, max_length=4000)


@tool("ask_manager", "Ask the project's manager and wait for the answer. Only for what you cannot look up.", AskManagerArgs, roles=(SUPPORT,))
async def ask_manager(ctx: ToolContext, args: AskManagerArgs) -> str:
    if ctx.run.support is None:
        raise ToolError("Not available.")
    await ctx.session.commit()  # no transaction is held while waiting
    return "Manager: " + await ctx.runs.support.ask_manager(ctx.run, args.question)


async def _file(ctx: ToolContext, file_id: int):
    if (turn := ctx.run.support) is None:
        raise ToolError("Not available.")
    row = await support_files.find(ctx.session, turn.support_agent_id, turn.conversation, turn.request_id, file_id, turn.checks)
    await ctx.session.commit()  # no transaction is held while reading
    return row


class ReadFileArgs(BaseModel):
    file: int = Field(description="Its id")
    start: int = Field(default=1, description="First line; negative: from the end (-100 = the last 100)")
    lines: int = Field(default=200, ge=1, le=support_files.LINES)
    column: int = Field(default=1, ge=1, description="First character, for a very long line")


@tool("read_file", "A file someone sent: lines of a text file, or an image itself.", ReadFileArgs, roles=(SUPPORT,))
async def read_file(ctx: ToolContext, args: ReadFileArgs) -> str | ToolCallResult:
    row = await _file(ctx, args.file)
    if row.kind != support_files.IMAGE:
        return await support_files.read(row, args.start, args.lines, args.column)
    if not ctx.run.support.images:
        raise ToolError("Your model cannot see images. Say so in your answer; do not guess what is in it.")
    return await support_files.picture(row)


class SearchFileArgs(BaseModel):
    file: int = Field(description="Its id")
    query: str = Field(min_length=1, max_length=200, description="Text, any case; a|b finds either")
    context: int = Field(default=1, ge=0, le=5, description="Lines around each match")
    start: int = Field(default=1, ge=1, description="From this line on")


@tool("search_file", "Find lines in a text file someone sent.", SearchFileArgs, roles=(SUPPORT,))
async def search_file(ctx: ToolContext, args: SearchFileArgs) -> str:
    row = await _file(ctx, args.file)
    if row.kind == support_files.IMAGE:
        raise ToolError("This is an image: read_file shows it.")
    return await support_files.search(row, args.query, args.context, args.start)


class SupportAgentsArgs(BaseModel):
    action: Literal["list", "create", "update"] = "list"
    agent: str = Field(default="", description="update: id or name")
    name: str | None = Field(default=None, max_length=100)
    model: str | None = Field(default=None, max_length=100, description='"" = default small model')
    effort: str | None = Field(default=None, max_length=20)
    instructions: str | None = Field(default=None, max_length=20000)
    notes: list[Annotated[str, Field(max_length=1000)]] | None = Field(default=None, max_length=50, description="Replaces its notes: what it must (not) do or reveal")
    enabled: bool | None = None
    only_relevant: bool | None = Field(default=None, description="Leaves messages not for it unanswered (no_reply)")
    context_tokens: int | None = Field(default=None, ge=5000, le=1_000_000, description="A conversation past this context starts a fresh session with a recap")
    idle_minutes: int | None = Field(default=None, ge=1, le=1440, description="... as after this long without a turn")
    batch_seconds: int | None = Field(default=None, ge=0, le=300, description="Messages this close together make one turn")


def _line(agent) -> str:
    allowed = ",".join(p for p in support_service.PERMISSIONS if (agent.permissions or {}).get(p)) or "none"
    key = "key" if agent.key_hash else "no key"
    takes = ",".join([*(agent.file_types or []), *(["images"] if agent.images else [])]) or "none"
    check = f", check: {agent.check_mode}" if agent.check_mode else ""
    return f"#{agent.id} {agent.name} [{'on' if agent.enabled else 'off'}, {key}{', only relevant' if agent.only_relevant else ''}{check}] {agent.model or 'default model'}; may: {allowed}; files: {takes}; notes: {len(agent.notes or [])}; fresh past {agent.context_tokens} tokens or {agent.idle_minutes} min, batch {agent.batch_seconds}s"


@tool(
    "support_agents",
    "Support agents answer outside questions via API (briefing support). List, create or update name, model, effort, instructions, notes, only_relevant, context limits, batching; permissions, files, the check of messages, rate limits and keys only people set.",
    SupportAgentsArgs,
    roles=(MANAGER,),
)
async def support_agents(ctx: ToolContext, args: SupportAgentsArgs) -> str:
    fields = args.model_dump(exclude_unset=True, exclude={"action", "agent"})
    config = SupportAgentConfig(**fields)
    if args.action == "list":
        return "\n".join(_line(a) for a in await support_service.list_for_project(ctx.session, ctx.project.id)) or "No support agents."
    if args.action == "create":
        if not args.name:
            raise ToolError("Give a name.")
        agent, _ = await support_service.create(ctx.session, ctx.project.id, config, with_key=False)
        return f"Created {_line(agent)}. People of the project give it permissions and a key under Support."
    if not args.agent:
        raise ToolError("Give agent (id or name).")
    agent = await support_service.resolve(ctx.session, ctx.project.id, args.agent)
    return "Updated " + _line(await support_service.update(ctx.session, agent, config))
