"""A build's output: a file its container writes to, read by offset. At most ``HEAD`` bytes from its start
and ``TAIL`` from its end are kept: a build that prints without end goes on, but the middle goes (a hole in
the file, so nothing the container has open changes). While it runs only the head is readable; at the end a
line says how much is missing and the tail follows. So what was read once never changes."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path

HEAD = 64 * 1024 * 1024
TAIL = 8 * 1024 * 1024
BLOCK = 4096
_PUNCH_KEEP_SIZE = 0x02 | 0x01
_libc = ctypes.CDLL(None, use_errno=True)


def _size(path: Path) -> int:
    try:
        return path.lstat().st_size
    except OSError:
        return 0


def _notice(size: int) -> bytes:
    return f"\n[... {size - HEAD - TAIL} bytes of output left out by PlainBoard ...]\n".encode()


def length(path: Path, ended: bool) -> int:
    size = _size(path)
    if not ended:
        return min(size, HEAD)
    return size if size <= HEAD + TAIL else HEAD + len(_notice(size)) + TAIL


def read(path: Path, ended: bool, offset: int, limit: int) -> bytes:
    size = _size(path)
    if size == 0:
        return b""
    end = min(offset + limit, length(path, ended))
    parts = []
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as fh:

        def piece(at: int, start: int, count: int) -> None:
            """What of [offset, end) falls on the ``count`` bytes that are readable from ``at`` and lie at ``start``."""
            first, last = max(offset, at), min(end, at + count)
            if first < last:
                fh.seek(start + first - at)
                parts.append(fh.read(last - first))

        if not ended or size <= HEAD + TAIL:
            piece(0, 0, size)
        else:
            notice = _notice(size)
            piece(0, 0, HEAD)
            parts.append(notice[max(0, offset - HEAD) : max(0, end - HEAD)])
            piece(HEAD + len(notice), size - TAIL, TAIL)
    return b"".join(parts)


def trim(path: Path) -> None:
    """Give the disk back what lies between head and tail."""
    size = _size(path)
    last = (size - TAIL) // BLOCK * BLOCK
    if last - HEAD < TAIL:
        return
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    try:
        _libc.fallocate(fd, _PUNCH_KEEP_SIZE, ctypes.c_int64(HEAD), ctypes.c_int64(last - HEAD))  # a file system that can't keeps it: it counts
    finally:
        os.close(fd)
