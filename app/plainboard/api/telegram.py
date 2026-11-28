"""Telegram in the settings (#23): the bot's token, linking the admin's account, the address links lead to."""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from ..schemas import UTCDateTime
from ..services import settings as settings_service
from ..services import telegram as telegram_service
from ..services.errors import ServiceError
from .deps import Session, Who

router = APIRouter(prefix="/api/settings/telegram", tags=["telegram"])


class TelegramLinked(BaseModel):
    name: str
    tg_name: str = ""


class TelegramOut(BaseModel):
    has_token: bool
    bot: str = ""
    linked: TelegramLinked | None = None
    code_pending: bool = False
    web_url: str = ""
    public_url: str = ""


class TelegramIn(BaseModel):
    token: str | None = Field(default=None, max_length=200)  # "" removes the bot
    web_url: str | None = Field(default=None, max_length=300)
    public_url: str | None = Field(default=None, max_length=300)  # https only: Telegram opens Mini Apps over HTTPS


class TelegramCode(BaseModel):
    code: str
    expires_at: UTCDateTime


def _wake(request: Request) -> None:
    if watcher := getattr(request.app.state, "telegram", None):
        watcher.wake()


@router.get("", response_model=TelegramOut)
async def get_telegram(session: Session) -> TelegramOut:
    return TelegramOut(**await telegram_service.view(session))


@router.put("", response_model=TelegramOut)
async def put_telegram(body: TelegramIn, session: Session, request: Request) -> TelegramOut:
    if body.web_url is not None:
        url = body.web_url.strip()
        if url and not url.startswith(("http://", "https://")):
            raise ServiceError("The address starts with http:// or https://")
        await settings_service.update(session, {"telegram_web_url": url})
    if body.public_url is not None:
        url = body.public_url.strip().rstrip("/")
        if url and not url.startswith("https://"):
            raise ServiceError("The Mini App needs an https:// address")
        await settings_service.update(session, {"telegram_public_url": url})
    if body.token is not None:
        await telegram_service.set_token(session, request.app.state.telegram.client, body.token)
    _wake(request)
    return TelegramOut(**await telegram_service.view(session))


@router.post("/code", response_model=TelegramCode)
async def new_code(session: Session, who: Who) -> TelegramCode:
    if who.user is None:
        raise ServiceError("Only a person signed in links their Telegram", 403)
    return TelegramCode(**await telegram_service.new_code(session, who.user))


@router.delete("/link", response_model=TelegramOut)
async def unlink(session: Session, request: Request) -> TelegramOut:
    await telegram_service.unlink(session)
    _wake(request)
    return TelegramOut(**await telegram_service.view(session))
