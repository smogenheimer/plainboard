"""How a question from outside is checked before a model answers it: the settings of a doc site (docs_assistant.py) or of
a support agent (support_check.py), made ready for the call. The verdicts: services/docs_check.py."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from plainboard_protocol import Credentials
from sqlalchemy.ext.asyncio import AsyncSession

from ..security import decrypt
from ..services import accounts as account_service
from ..services import docs_check
from ..services import settings as settings_service
from . import questions

if TYPE_CHECKING:
    from .run_manager import RunManager


@dataclass
class CheckSetup:
    """How this question is checked (#226): the settings when it was asked."""

    mode: str  # "model" | "jev"
    threshold: float
    fail_open: bool
    model: str = ""
    credentials: Credentials | None = None
    account_key: str | None = None
    key: str = ""  # Jev AI's, decrypted; never shown
    problem: str = ""  # why it cannot run: the check fails


async def setup(
    runs: RunManager, s: AsyncSession, *, mode: str, threshold: float, fail_open: bool, model: str, key_enc: str | None, whose: str,
    provider: str, manager, where, values: dict,
) -> CheckSetup:  # fmt: skip
    """``whose``: "the site", for the error. What keeps the check from running is its ``problem``."""
    out = CheckSetup(mode=mode, threshold=threshold, fail_open=fail_open)
    if mode == "jev":
        out.model = docs_check.JEV_MODEL
        out.key = decrypt(key_enc) if key_enc else ""
        if not out.key:
            out.problem = f"No Jev AI key is stored for {whose}"
        return out
    out.model = model
    if not out.model:
        try:
            catalog = await account_service.catalog(s, await runs.runner.providers())
        except Exception:
            catalog = []
        out.model = questions.default_model(provider, catalog)
    account = await account_service.pick(s, provider, manager, None, model=out.model, fresh=True, where=where)
    if account is None and (why := await account_service.shut_out(s, provider, manager) or await account_service.not_signed_in(s, provider, manager, where)):
        out.problem = f"The check model cannot run: {why}"
    out.credentials = settings_service.credentials(values, account=account_service.fields(account))
    out.account_key = account.key if account else None
    return out
