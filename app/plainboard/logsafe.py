"""Keeps secrets out of the log.

Telegram carries the bot's token in the path of every request (``/bot<token>/sendMessage``), and httpx logs
each request's URL at INFO. The token then stood in the container's log in the clear. Every line is masked
where it is written, so it also holds for a traceback or an error text that quotes the URL.
"""

from __future__ import annotations

import logging
import re

_TELEGRAM = re.compile(r"(api\.telegram\.org/(?:file/)?bot)[^/\s\"']+")


def mask(text: str) -> str:
    return _TELEGRAM.sub(r"\1***", text)


class MaskingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return mask(super().format(record))


def install(fmt: str) -> None:
    """Mask what the root logger's handlers write (call after ``logging.basicConfig``)."""
    for handler in logging.getLogger().handlers:
        handler.setFormatter(MaskingFormatter(fmt))
