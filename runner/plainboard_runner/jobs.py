"""Commands that outlive an agent's turn: the app starts them here and polls for their end.

State is in memory on purpose: a runner restart kills the processes too, and the app reports a
job this runner does not know as lost.

A mirror is a job without a process: it shows a build that runs on a build server (builds.py in the
protocol). The app appends its output and says its end; for everything else it is a job like any other.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import time
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

from plainboard_protocol import JobSpec, JobState, WorkspaceSpec
from plainboard_protocol.leaks import scrub

from . import deletions
from .config import JOBS_ROOT
from .workspace import resolve_workspace, tool_env

log = logging.getLogger(__name__)

TAIL_CHARS = 1000
STOP_GRACE_SECONDS = 10
STOP_POLL_SECONDS = 0.1
RETENTION_SECONDS = 7 * 24 * 3600
CLEANUP_WAIT = 40  # seconds a start waits for a cleanup in its folder; the app waits 60 for the answer


@dataclass
class Job:
    proc: asyncio.subprocess.Process | None  # none: a mirror
    log_path: Path
    exit_code: int | None = None  # a mirror's
    finished_at: float | None = None
    preview: str = ""
    stopping: asyncio.Task[None] | None = None
    cwd: Path | None = None


_jobs: dict[str, Job] = {}
_tasks: set[asyncio.Task[None]] = set()


def _spawn_task(coro) -> asyncio.Task[None]:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def prune() -> int:
    """Forget jobs and delete logs past the retention; the bytes that freed."""
    cutoff = time.time() - RETENTION_SECONDS
    for job_id, job in list(_jobs.items()):
        if job.finished_at and job.finished_at < cutoff:
            del _jobs[job_id]
    active = {job.log_path for job in _jobs.values()}
    freed = 0
    for file in JOBS_ROOT.glob("*.log"):
        try:
            st = file.stat()
            if file not in active and st.st_mtime < cutoff:
                file.unlink(missing_ok=True)
                freed += st.st_blocks * 512 or st.st_size  # blocks can lag behind on some file systems
        except OSError:
            pass
    return freed


async def _watch(job: Job, secrets: dict[str, str]) -> None:
    assert job.proc is not None
    await job.proc.wait()
    if job.stopping:  # the shell dies at once, its children may still say why they stopped
        await asyncio.wait([job.stopping])
    try:
        job.preview = await asyncio.to_thread(_preview, job.log_path, job.proc.returncode, secrets)
    except Exception:
        log.warning("Could not summarize job output", exc_info=True)
    finally:
        job.finished_at = time.time()


async def start(spec: JobSpec, cwd: Path | None = None) -> JobState:
    """``cwd``: a folder of the runner's own outside the workspaces (a train's clone)."""
    if cwd is None and not await deletions.starting(resolve_workspace(WorkspaceSpec(path=spec.workspace)), CLEANUP_WAIT):
        raise ValueError("PlainBoard still deletes build outputs in this folder because the disk is short: start the job again in a minute")
    if spec.id in _jobs and not _mirrors(spec.id):  # a running mirror is taken over: its build runs here after all
        raise ValueError(f"Job {spec.id} already exists")
    cwd = cwd or resolve_workspace(WorkspaceSpec(path=spec.workspace))
    cwd.mkdir(parents=True, exist_ok=True)
    JOBS_ROOT.mkdir(parents=True, exist_ok=True)
    prune()
    log_path = JOBS_ROOT / f"{spec.id}.log"
    with log_path.open("wb") as out:
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            spec.command,
            cwd=str(cwd),
            env={**os.environ, **tool_env(spec.credentials), **spec.env, "PLAINBOARD_JOB": spec.id},  # what it leaves running is found by these (leftovers.py)
            stdin=asyncio.subprocess.DEVNULL,
            stdout=out,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,  # its own process group, so stop() reaches its children too
        )
    job = Job(proc=proc, log_path=log_path, cwd=cwd)
    _jobs[spec.id] = job
    _spawn_task(_watch(job, {**spec.credentials.secrets, "GH_TOKEN": spec.credentials.github_token or ""}))
    log.info("Job %s started (pid %s)", spec.id, proc.pid)
    return _state(job)


def runs_in(folder: Path) -> bool:
    """Whether a job started in that folder still runs."""
    return any(j.cwd is not None and j.finished_at is None and j.cwd.is_relative_to(folder) for j in list(_jobs.values()))


def _mirrors(job_id: str) -> bool:
    job = _jobs.get(job_id)
    return job is not None and job.proc is None and job.finished_at is None


def mirror(job_id: str) -> JobState:
    """A job that only shows a build elsewhere. The same id again is the same mirror."""
    if job_id in _jobs and not _mirrors(job_id):
        raise ValueError(f"Job {job_id} already exists")
    if job_id not in _jobs:
        JOBS_ROOT.mkdir(parents=True, exist_ok=True)
        prune()
        log_path = JOBS_ROOT / f"{job_id}.log"
        log_path.write_bytes(b"")
        _jobs[job_id] = Job(proc=None, log_path=log_path)
    return _state(_jobs[job_id])


def _mirror(job_id: str) -> Job:
    if job_id not in _jobs:
        raise KeyError(job_id)
    if not _mirrors(job_id):
        raise ValueError(f"Job {job_id} is no running mirror")
    return _jobs[job_id]


def mirror_output(job_id: str, offset: int, data: bytes) -> int:
    """Output from ``offset`` on (what was there after it goes: the build began anew elsewhere); the length
    now. An offset past the end writes nothing: the app goes on from the length it is told."""
    with _mirror(job_id).log_path.open("r+b") as fh:
        size = fh.seek(0, os.SEEK_END)
        if offset > size:
            return size
        fh.truncate(offset)
        fh.seek(offset)
        fh.write(data)
        return offset + len(data)


async def end_mirror(job_id: str, exit_code: int, hide: list[str]) -> JobState:
    job = _mirror(job_id)
    try:
        preview = await asyncio.to_thread(_preview, job.log_path, exit_code, dict(enumerate(hide)))
    except Exception:
        log.warning("Could not summarize a build's output", exc_info=True)
        preview = ""
    if _jobs.get(job_id) is job and job.finished_at is None:  # not taken over meanwhile
        job.exit_code, job.preview, job.finished_at = exit_code, preview, time.time()
    return _state(job)


SCAN_BYTES = 256 * 1024
ERROR = re.compile(r"(?i)\b(?:\w*errors?|fail(?:ed|ures?)?|fatal|\w*exception|panicked|panic|traceback|denied|killed|timeout|not found|no such file)\b|^E +")
WARNING = re.compile(r"(?i)\b(?:\w*warnings?|warn|deprecated)\b")


def _preview(path: Path, code: int | None, secrets: Mapping[object, str]) -> str:
    """Bound the scan even for a server log. Leave the literal tail and full log alone."""
    with path.open("rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        if size <= SCAN_BYTES:
            data = fh.read(SCAN_BYTES)
        else:
            # Keep complete lines from both ends, including early build errors.
            head = fh.read(SCAN_BYTES // 2).rpartition(b"\n")[0]
            fh.seek(size - SCAN_BYTES // 2)
            tail = fh.read(SCAN_BYTES // 2).partition(b"\n")[2]
            data = head + b"\n...\n" + tail if tail else b""
    text = data.decode(errors="replace")
    if not text:
        return ""
    for value in sorted(secrets.values(), key=len, reverse=True):
        if len(value) >= 6:
            text = text.replace(value, "[hidden]")
    text = scrub(text).strip()
    lines = []
    for line, copies in groupby(text.splitlines()):
        count = sum(1 for _ in copies)
        lines.append(line if count == 1 else f"{line} (×{count})")
    text = "\n".join(lines)
    if len(text) <= TAIL_CHARS:
        return text

    errors = [i for i, line in enumerate(lines) if ERROR.search(line)]
    warnings = [i for i, line in enumerate(lines) if WARNING.search(line)]
    if not errors and not warnings:
        return "…\n" + text[-(TAIL_CHARS - 2 if code else 350):]
    # Reserve room for both kinds of diagnostic and the final test/build summary.
    chosen = set(errors[:2] + warnings[:1])
    width = (TAIL_CHARS - 270) // len(chosen)
    context = []
    for i in sorted(chosen):
        line = lines[i]
        match = ERROR.search(line) or WARNING.search(line)
        pos = max(0, match.start() - width // 3) if match else 0
        message = ("…" if pos else "") + line[pos : pos + width - 8]
        if len(line) > pos + width - 8:
            message += "…"
        room = (width - len(message) - 8) // 2
        if room > 8:
            if i and i - 1 not in chosen:
                message = lines[i - 1][-room:] + "\n" + message
            if i + 1 < len(lines) and i + 1 not in chosen:
                message += "\n" + lines[i + 1][:room]
        if message not in text[-220:]:
            context.append(message)
    summary = f"Log matches: {len(errors)} error, {len(warnings)} warning"
    return "\n…\n".join([summary, *context, text[-220:]])


def _tail(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, path.stat().st_size - TAIL_CHARS * 4))
            return fh.read().decode(errors="replace").strip()[-TAIL_CHARS:]
    except OSError:
        return ""


def output(job_id: str, limit: int) -> str | None:
    """The end of a job's output so far, while the runner knows the job (``None``: it does not)."""
    job = _jobs.get(job_id)
    if job is None:
        return None
    try:
        with job.log_path.open("rb") as fh:
            fh.seek(max(0, job.log_path.stat().st_size - limit))
            return fh.read().decode(errors="replace")
    except OSError:
        return ""


def forget(job_id: str) -> bool:
    """Drop an ended job and delete its log. False: unknown or still running."""
    job = _jobs.get(job_id)
    if job is None or job.finished_at is None:
        return False
    del _jobs[job_id]
    job.log_path.unlink(missing_ok=True)
    return True


def _state(job: Job) -> JobState:
    running = job.finished_at is None
    return JobState(running=running, exit_code=job.proc.returncode if job.proc else job.exit_code, log_path=str(job.log_path), tail="" if running else _tail(job.log_path), preview=job.preview)


def status(ids: list[str]) -> dict[str, JobState]:
    return {job_id: _state(_jobs[job_id]) for job_id in ids if job_id in _jobs}


def is_running(job_id: str) -> bool:
    job = _jobs.get(job_id)
    return job is not None and job.finished_at is None


def running_ids() -> list[str]:
    return [job_id for job_id in _jobs if is_running(job_id)]


def sessions(ids: list[str]) -> dict[int, str]:
    """Session id -> job id of those that still run: a job's shell leads a session of its own (see ``start``)."""
    return {job.proc.pid: job_id for job_id in ids if (job := _jobs.get(job_id)) and job.proc and job.finished_at is None}


def _signal_group(job: Job, sig: signal.Signals) -> None:
    assert job.proc is not None
    try:
        os.killpg(job.proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _group_runs(group: int) -> bool:
    """Whether a process of the group still runs. One that ended but is not reaped yet (the container's
    first process does that for orphans, a moment later) does not count."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        pids = [name for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        return True  # no /proc on this system
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                state, _ppid, pgrp = fh.read().rpartition(")")[2].split()[:3]
        except (OSError, ValueError):
            continue
        if int(pgrp) == group and state not in "ZX":
            return True
    return False


async def _stop(job: Job) -> None:
    """The whole group gets the grace period, not only the shell. Then what is left is killed."""
    assert job.proc is not None
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while _group_runs(job.proc.pid):
        if time.monotonic() >= deadline:
            _signal_group(job, signal.SIGKILL)
            return
        await asyncio.sleep(STOP_POLL_SECONDS)


def stop(job_id: str) -> bool:
    job = _jobs.get(job_id)
    if job is None or job.finished_at is not None or job.proc is None:  # a mirror's build is stopped by the app
        return False
    if job.stopping is None:  # a second signal would cut short what the first one started
        if job.proc.returncode is not None:
            return False  # it ended by itself, only its summary is not ready yet
        _signal_group(job, signal.SIGTERM)
        job.stopping = _spawn_task(_stop(job))
    return True
