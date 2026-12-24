"""What a build server says, cut to what it may be (#307). It is somebody's machine, maybe a stranger's to most of the
installation, so nothing of it is taken as it comes: an answer has a size and a time, numbers are finite and within
reason, texts are short and can be stored, names and ids look like ones. Lies that remain (a build that passed when it
did not) are the business of the projects that chose the server."""

from __future__ import annotations

import math
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx
from plainboard_protocol.builds import BUILD_ID, MAX_OBJECTS, NAME, SHA, BuilderStatus, BuildHeads, BuildsKnown, BuildState

ANSWER = 4 * 1024 * 1024  # bytes of an answer, unless it is asked for more
UNREAD = 32 * 1024 * 1024  # bytes of a stream nobody has read yet: then the line is cut
OUTPUT = 80 * 1024 * 1024  # a build's whole output: a builder keeps less (its output.py)
RESULTS = 4200 * 1024 * 1024  # the archive of result files (BuildSpec.results_max_mb and its headers)
KNOWN = 2000  # builds one server knows
WARM = 2000  # projects it has folders of, and folders of each
MEMORY_MB, DISK_MB, DISK_GB, CPUS = 16 * 1024**2, 1024**3, 1024**2, 4096
LATEST = 1e11  # unix time


class _Bounded(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, most: int, request: httpx.Request) -> None:
        self._stream, self._left, self._request = stream, most, request

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._stream:
            self._left -= len(chunk)
            if self._left < 0:
                raise httpx.ReadError("The build server's answer is too large", request=self._request)
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class Bounded(httpx.AsyncBaseTransport):
    """A line to a build server. Of an answer it takes ``extensions["most"]`` bytes (else ``ANSWER``); one that is
    packed (it could unfold to anything) or no answer at all is a broken line."""

    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        self._transport = transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            resp = await self._transport.handle_async_request(request)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise httpx.ReadError("The build server gave no proper answer", request=request) from exc
        if resp.headers.get("content-encoding", "identity") != "identity":
            await resp.aclose()
            raise httpx.ReadError("The build server gave no proper answer", request=request)
        resp.stream = _Bounded(resp.stream, request.extensions.get("most") or ANSWER, request)  # type: ignore[arg-type]
        return resp

    async def aclose(self) -> None:
        await self._transport.aclose()


def text(value: Any, most: int = 500) -> str:
    """Nothing a database or a log chokes on."""
    said = str(value or "")[:most].encode(errors="replace").decode()
    return "".join(c if c >= " " or c in "\n\t" else " " for c in said)


def number(value: float, most: float) -> Any:
    return 0.0 if isinstance(value, float) and not math.isfinite(value) else min(max(value, type(value)(0)), type(value)(most))


def _time(value: float | None) -> float | None:
    return value if value is not None and 0 < value < LATEST else None


def hello(said: dict[str, Any]) -> dict[str, Any]:
    """What is kept of a hello."""
    features, update = said.get("features"), said.get("update")
    failed = update.get("failed") if isinstance(update, dict) else None
    out: dict[str, Any] = {"version": text(said.get("version"), 64), "features": [f for f in features[:100] if isinstance(f, str) and len(f) < 100] if isinstance(features, list) else []}
    if isinstance(failed, dict):
        at = failed.get("at")
        out["update"] = {"failed": {"commit": text(failed.get("commit"), 64), "reason": text(failed.get("reason"), 300), "at": number(float(at), LATEST) if isinstance(at, (int, float)) else 0.0}}
    return out


def status(said: BuilderStatus) -> BuilderStatus:
    warm = {p: [n for n in slots[:WARM] if re.match(NAME, n)] for p, slots in list(said.warm.items())[:WARM]}
    return said.model_copy(update={
        "problem": text(said.problem), "arch": text(said.arch, 20), "cpus": number(said.cpus, CPUS), "memory_mb": number(said.memory_mb, MEMORY_MB),
        "disk_total_gb": number(said.disk_total_gb, DISK_GB), "disk_free_gb": number(said.disk_free_gb, DISK_GB), "disk_used_gb": number(said.disk_used_gb, DISK_GB), "warm": warm,
    })  # fmt: skip


def heads(said: BuildHeads) -> BuildHeads:
    return BuildHeads(have=[x for x in said.have if re.match(SHA, x)][:MAX_OBJECTS])


def state(said: BuildState) -> BuildState:
    code, error, size = said.exit_code, text(said.results_error), number(said.results_bytes, 2**62)
    if size > RESULTS and not error:
        error = "they are too large"
    return said.model_copy(update={
        "detail": text(said.detail), "exit_code": code if code is None or abs(code) < 2**31 else 1, "output_bytes": number(said.output_bytes, OUTPUT),
        "started_at": _time(said.started_at), "finished_at": _time(said.finished_at), "peak_memory_mb": number(said.peak_memory_mb, MEMORY_MB),
        "cpu_seconds": number(said.cpu_seconds, 1e9), "disk_mb": number(said.disk_mb, DISK_MB), "results_bytes": 0 if error else size,
        "results_missing": [text(x, 1000) for x in said.results_missing[:100]], "results_error": error,
    })  # fmt: skip


def known(said: BuildsKnown) -> dict[str, BuildState]:
    return {key: state(x) for key, x in list(said.builds.items())[:KNOWN] if re.match(BUILD_ID, key)}
