"""Signed addresses for files, so an MCP client moves a file with curl instead of in a tool call (#40).

``mcp_server.upload_url`` signs an upload address for one ticket and file name; ``get_attachment`` signs a
download address for one attachment. Both are made for the token that asked and stop working with it
(revoked, expired, its person switched off, tokens off). They carry no secret: what they allow is checked
again when they are used, with the token's rights (``access.check``). An upload address works once.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import UsedNonce, User, utcnow
from ..security import sign, unsign
from . import access
from . import personal_tokens as token_service
from .access import Principal
from .errors import ServiceError

UPLOAD, DOWNLOAD = "file-upload", "file-download"
MAX_AGE = 15 * 60  # seconds an address is valid


@dataclass(frozen=True)
class Link:
    user: User
    principal: Principal
    data: dict


def upload_token(token_id: int, task_id: int, filename: str, replaces: int | None) -> str:
    return sign({"p": token_id, "t": task_id, "f": filename, "r": replaces, "n": secrets.token_hex(16)}, UPLOAD)


def download_token(token_id: int, attachment_id: int) -> str:
    return sign({"p": token_id, "a": attachment_id}, DOWNLOAD)


async def redeem(session: AsyncSession, signed: str, purpose: str, key: str, row_id: int, method: str, route: str, param: str) -> Link:
    """Who the address was made for, if it is ours, recent, for this row (``key`` in it), and the token may
    still do this through ``route``. Raises otherwise."""
    data = unsign(signed, purpose, MAX_AGE)
    if not isinstance(data, dict) or data.get(key) != row_id:
        raise ServiceError("This address is not valid (any more): ask for a new one.", 403)
    found = await token_service.still_valid(session, int(data["p"]))
    if found is None:
        raise ServiceError("The token this address was made for is no longer valid.", 403)
    user, token = found
    principal = Principal(user=user, token_id=token.id, read_only=token.read_only)
    await access.check(session, principal, method, route, {param: row_id})
    return Link(user, principal, data)


async def use_once(session: AsyncSession, nonce: str) -> None:
    """Marks a one-time address used; raises if it was used already. Records older than the addresses go."""
    await session.execute(delete(UsedNonce).where(UsedNonce.used_at < utcnow() - timedelta(seconds=MAX_AGE + 60)))
    session.add(UsedNonce(nonce=nonce))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ServiceError("This upload address was used already: ask for a new one.", 410) from None
