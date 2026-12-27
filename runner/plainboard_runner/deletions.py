"""Deleting in an agent's folder (or a train's clone) and starting a turn or job (a check) there exclude each other here too. The app's gate
(``services/cleanup.Gate``) opens when it no longer waits for a cleanup (its request timed out, the connection broke, it
was started anew), but the cleanup goes on in its thread here, or only begins once a thread is free."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from . import config

POLL = 0.1

_lock = threading.Lock()
_deleting: set[str] = set()  # agent folders a cleanup works in now
_started: dict[str, float] = {}  # agent folder → when a turn or job was last started there
_begins: dict[str, int] = {}  # folders a job starts in right now: not among the jobs yet


def _folder(path: str | Path) -> str | None:
    """The agent folder a path is in (two levels below the workspaces root), or the train's clone."""
    from .trains import trains_root  # it imports jobs, which imports this

    path = Path(path).resolve()
    for root, depth in ((config.WORKSPACES_ROOT.resolve(), 2), (trains_root().resolve(), 1)):
        parts = path.relative_to(root).parts if path.is_relative_to(root) else ()
        if len(parts) >= depth:
            return str(root.joinpath(*parts[:depth]))
    return None


def overtaken(path: str | Path, asked: float) -> bool:
    """A turn or job was started in the path's folder after this cleanup was asked for (``time.monotonic``): nothing more
    may go there."""
    return _started.get(_folder(path) or "", float("-inf")) >= asked


@contextlib.contextmanager
def claim(path: str | Path) -> Iterator[bool]:
    """Around a cleanup in the path's agent folder; False: another one works there. Ask ``overtaken`` inside, before each deletion."""
    folder = _folder(path)
    if folder is None:  # no agent's folder: nothing starts there
        yield True
        return
    with _lock:
        free = folder not in _deleting
        _deleting.add(folder)
    try:
        yield free
    finally:
        if free:
            with _lock:
                _deleting.discard(folder)


def beginning(path: str | Path) -> bool:
    return _begins.get(_folder(path) or "", 0) > 0


@contextlib.contextmanager
def begin(path: str | Path) -> Iterator[None]:
    """Around ``starting`` and the start itself, until the job counts as running: no cleanup begins in between."""
    folder = _folder(path) or ""
    with _lock:
        _begins[folder] = _begins.get(folder, 0) + 1
    try:
        yield
    finally:
        with _lock:
            _begins[folder] -= 1


async def starting(path: str | Path, limit: float | None = None) -> bool:
    """Before a turn or job starts in a folder: a cleanup there deletes nothing more, what it deletes right now is waited
    for. False: it still does after ``limit`` seconds."""
    folder = _folder(path)
    if folder is None:
        return True
    with _lock:
        _started[folder] = time.monotonic()
    until = None if limit is None else time.monotonic() + limit
    while folder in _deleting:
        if until is not None and time.monotonic() >= until:
            return False
        await asyncio.sleep(POLL)
    return True
