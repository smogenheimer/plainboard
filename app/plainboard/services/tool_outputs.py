"""Read-only board results kept in memory for one turn, after checking access and hiding secrets."""

from __future__ import annotations

import secrets
from collections.abc import Callable

from .errors import ServiceError

LISTS = {"search_history", "doc_search", "list_tasks", "get_board_summary", "list_notes", "list_assignments", "list_signals", "list_runs"}
# Keep full details and paginated doc listings with their next offset intact on first read.
DETAILS = {"get_task", "get_comments", "get_note", "get_idea", "read_doc_page", "list_docs"}
READS = LISTS | DETAILS
PREVIEW = 2400
BUDGET = 1_000_000


class ToolOutputs:
    def __init__(self) -> None:
        self.results: dict[str, tuple[str, str]] = {}
        self.size = 0

    def compact(self, name: str, text: str, redact: Callable[[str], str]) -> str:
        if len(text) < 800 or name not in READS:
            return text
        text = redact(text)
        for key, result in self.results.items():
            if result == (name, text):
                return f"Same {name} result ({len(text)} chars). Reload this turn: read_output(id={key!r})."
        key = self._keep(name, text)
        if key is None or name in DETAILS or len(text) <= PREVIEW:
            return text
        return _start(key, text, PREVIEW)

    def clip(self, name: str, text: str, limit: int, redact: Callable[[str], str]) -> str:
        """One long text inside a result of ``name``: its start, and where the rest is."""
        text = redact(text.strip())
        if len(text) <= limit or (key := self._keep(name, text)) is None:
            return text
        return _start(key, text, limit)

    def put(self, name: str, text: str, said: str, redact: Callable[[str], str]) -> str:
        """What a result of ``name`` leaves out, as one line saying what it is and where."""
        text = redact(text)
        key = self._keep(name, text)
        return text if key is None else f"({said}, {len(text)} chars. Read this turn: read_output(id={key!r}).)"

    def _keep(self, name: str, text: str) -> str | None:
        """The id to read it with; None: no room left (never evict a page already promised to the agent)."""
        for key, result in self.results.items():
            if result == (name, text):
                return key
        if self.size + len(text) > BUDGET:
            return None
        key = secrets.token_hex(6)
        self.results[key] = (name, text)
        self.size += len(text)
        return key

    def read(self, key: str, offset: int, limit: int, find: str, allowed: Callable[[str], bool]) -> str:
        result = self.results.get(key)
        if result is None or not allowed(result[0]):
            raise ServiceError("No such output in this turn. Repeat the original query.")
        text = result[1]
        if offset >= len(text):
            raise ServiceError(f"Only {len(text)} characters in this output.")
        if find:
            at = text.find(find, offset)
            if at < 0:
                raise ServiceError("No matching text from this offset.")
            offset = max(offset, at - min(200, limit // 4))
        end = offset + limit
        more = f"\n… {end}/{len(text)} chars. More: read_output(id={key!r}, offset={end})." if end < len(text) else ""
        return text[offset:end] + more


def _start(key: str, text: str, limit: int) -> str:
    end = text.rfind("\n", limit // 2, limit) + 1 or limit
    return text[:end] + f"\n… {end}/{len(text)} chars. More this turn: read_output(id={key!r}, offset={end})."
