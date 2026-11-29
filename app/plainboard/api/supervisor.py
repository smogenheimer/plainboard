"""The supervisor for the admin (#27-#29): its settings, the chat, its proposals.

The chat itself is the supervisor agent's conversation: the web UI reads it with ``/api/agents/{id}/conversation``
like any agent's (an admin has every project, the hidden one too). Messages go through ``/api/supervisor/messages``,
which answers without a model when no subscription has room.
"""

from __future__ import annotations

from fastapi import APIRouter
from sqlalchemy import select

from ..models import Attachment, Decision, Proposal, ProposalStatus
from ..schemas import ProposalDecided, ProposalDecision, ProposalOut, SupervisorMessageIn, SupervisorOut, SupervisorSent, SupervisorUpdate
from ..services import accounts as account_service
from ..services import agents as agent_service
from ..services import board as board_service
from ..services import decisions as decision_service
from ..services import supervisor as supervisor_service
from .deps import Runs, Session, Who

router = APIRouter(prefix="/api/supervisor", tags=["supervisor"])


def _out(agent) -> SupervisorOut:
    return SupervisorOut(
        agent_id=agent.id, project_id=agent.project_id, provider=agent.provider, model=agent.model, effort=agent.effort, account_id=agent.account_id, instructions=agent.instructions
    )


async def _proposal_out(session: Session, proposal: Proposal) -> ProposalOut:
    """A proposal; an answer also names the request's current evidence, so the user's press sends what was shown."""
    out = ProposalOut.model_validate(proposal)
    if proposal.kind == "answer" and (request_id := (proposal.data or {}).get("request_id")):
        decision = await session.get(Decision, int(request_id))
        if decision is not None:
            out.attachment_ids = decision_service.evidence_ids(await board_service.decision_out(session, decision))
            order = {attachment_id: n for n, attachment_id in enumerate(out.attachment_ids)}
            found = await session.scalars(select(Attachment).where(Attachment.id.in_(out.attachment_ids)))
            out.attachments = [await board_service.attachment_out(session, a) for a in sorted(found, key=lambda a: order[a.id])]
    return out


@router.get("", response_model=SupervisorOut)
async def get_supervisor(session: Session) -> SupervisorOut:
    return _out(await supervisor_service.agent(session))


@router.put("", response_model=SupervisorOut)
async def update_supervisor(body: SupervisorUpdate, session: Session) -> SupervisorOut:
    """Model, effort, an account of its own (the reserved room can be a subscription just for it), instructions."""
    agent = await supervisor_service.agent(session)
    if body.provider:
        agent.provider = body.provider
    if body.model:
        agent.model = body.model
    if body.effort is not None:
        agent.effort = body.effort or None
    if body.clear_account:
        agent.account_id = None
    elif body.account_id is not None:
        await account_service.check_pin(session, body.account_id, agent.provider, agent.project_id)
        agent.account_id = body.account_id
    if body.instructions is not None:
        agent.instructions = body.instructions
    await session.commit()
    await agent_service.publish(session, agent)
    return _out(agent)


@router.post("/messages", response_model=SupervisorSent, status_code=202)
async def send_message(body: SupervisorMessageIn, session: Session, runs: Runs, who: Who) -> SupervisorSent:
    run, plain = await supervisor_service.send(session, runs, body.text, who.user)
    return SupervisorSent(run_id=run.id if run else None, plain=plain)


@router.post("/new", status_code=204)
async def start_fresh(session: Session, runs: Runs) -> None:
    """The next message starts a new conversation (``/neu`` in Telegram)."""
    await supervisor_service.start_fresh(session, runs)


@router.get("/proposals", response_model=list[ProposalOut])
async def list_proposals(session: Session, open: bool = False, limit: int = 50, before_id: int | None = None, decided: bool = False) -> list[ProposalOut]:
    q = select(Proposal).order_by(Proposal.id.desc()).limit(max(1, min(limit, 200)))
    if open:
        q = q.where(Proposal.status == ProposalStatus.OPEN)
    elif decided:
        q = q.where(Proposal.status.in_((ProposalStatus.DONE, ProposalStatus.DECLINED, ProposalStatus.FAILED)))
    if before_id is not None:
        q = q.where(Proposal.id < before_id)
    return [await _proposal_out(session, p) for p in await session.scalars(q)]


@router.post("/proposals/{proposal_id}", response_model=ProposalDecided)
async def decide(proposal_id: int, body: ProposalDecision, session: Session, runs: Runs, who: Who) -> ProposalDecided:
    proposal = await supervisor_service.get_proposal(session, proposal_id)
    proposal, run, plain = await supervisor_service.decide(session, runs, proposal, body.action, who.user, body.text, attachment_ids=body.attachment_ids)
    sent = SupervisorSent(run_id=run.id if run else None, plain=plain) if (run or plain) else None
    return ProposalDecided(proposal=await _proposal_out(session, proposal), sent=sent)
