"""The code of a build that runs on a build server (plainboard_protocol/builds.py): what a clone on this
runner looks like at a commit (branches, tags, submodules), and the commits as git packs, without what the
builder already has. Streamed: nothing is held in memory or on disk, however large the repository is."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit

from plainboard_protocol import WorkspaceSpec
from plainboard_protocol.builds import MAX_REFS, REF, BuildCode, BuildDescription, BuildPackSpec, BuildPlace, BuildSubmodule

from . import trains
from .workspace import WorkspaceError, resolve_workspace

CHUNK = 64 * 1024
FIRST_BYTES_SECONDS = 600  # git counts the objects before the pack begins


class NoCommit(WorkspaceError):
    """The clone or the commit is not here."""


class NotThere(WorkspaceError):
    """A build server can't have what this clone has."""


def clone(spec: BuildPlace) -> Path:
    if (spec.train is None) == (spec.workspace is None):
        raise WorkspaceError("Name either a train or a workspace")
    if spec.train is not None:
        root = trains.trains_root().resolve()
        path = trains.folder(spec.train).resolve()
        if root not in path.parents:
            raise WorkspaceError("Not a train's clone")
    else:
        if not spec.folder:
            raise WorkspaceError("The clone's folder is missing")
        root = resolve_workspace(WorkspaceSpec(path=spec.workspace or ""))
        path = (root / spec.folder).resolve()
        if root not in path.parents:
            raise WorkspaceError("Not a folder of this workspace")
    if not (path / ".git").exists():
        raise NoCommit("There is no clone here")
    return path


def _submodule(where: Path, path: str) -> Path | None:
    """The folder of a submodule that is checked out in the clone."""
    folder = (where / path).resolve()
    return folder if where in folder.parents and (folder / ".git").exists() else None


async def _git(where: Path, *args: str, stdin: bytes | None = None) -> bytes:
    # No pipe without input: git may have ended before it is closed, which uvicorn's event loop takes as an error.
    proc = await asyncio.create_subprocess_exec("git", *args, cwd=str(where), stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate(stdin)
    if proc.returncode:
        raise WorkspaceError(f"git {args[0]} failed: {err.decode(errors='replace').strip()[-500:]}")
    return out


async def _known(where: Path, objects: list[str]) -> dict[str, str]:
    """Which of these objects (commits, tags) the clone has, and what they are."""
    out = await _git(where, "cat-file", "--batch-check=%(objectname) %(objecttype)", stdin="".join(f"{c}\n" for c in objects).encode())
    return {name: kind for name, _, kind in (line.partition(" ") for line in out.decode().splitlines()) if kind != "missing"}


def public_url(url: str) -> str:
    """A remote's address without any sign-in; empty for one that means nothing on another machine."""
    if re.match(r"[\w.-]+@[\w.-]+:(?!//)\S+$", url):  # git@host:path
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("https", "http", "ssh", "git") or not parts.netloc:
        return ""
    user, _, host = parts.netloc.rpartition("@")
    user = user.partition(":")[0] + "@" if user and parts.scheme == "ssh" else ""
    return f"{parts.scheme}://{user}{host}{parts.path}"


async def _look(where: Path, commit: str) -> tuple[BuildCode, list[tuple[str, str]]]:
    """A repository at a commit, and the submodules it records there (path, commit)."""
    if (await _git(where, "rev-parse", "--is-shallow-repository")).strip() == b"true":
        raise NotThere("its history is not complete (a shallow clone)")
    listed = [line.split(" ") for line in (await _git(where, "for-each-ref", "--format=%(objectname) %(refname) %(symref)", "refs/heads", "refs/tags", "refs/remotes")).decode(errors="replace").splitlines()]
    if len(listed) > MAX_REFS:
        raise NotThere(f"it has more than {MAX_REFS} branches and tags")
    known = await _known(where, [commit, *{sha for sha, _, _ in listed}])
    if known.get(commit) != "commit":
        raise NoCommit(f"The commit {commit[:12]} is not in this clone")
    refs = {name: f"ref: {target}" if target else sha for sha, name, target in listed if sha in known and re.match(REF, name) and "\ufffd" not in name}
    refs = {name: to for name, to in refs.items() if not to.startswith("ref: ") or to[5:] in refs}
    for name in await _filters(where, commit):
        raise NotThere(f"its files go through the git filter “{name}”" + (" (Git LFS)" if name == "lfs" else ""))
    head = await _maybe(where, "symbolic-ref", "-q", "HEAD")
    branch = head.removeprefix("refs/heads/") if refs.get(head) == commit else ""
    code = BuildCode(commit=commit, branch=branch, refs=refs, origin=public_url(await _maybe(where, "config", "--get", "remote.origin.url")))
    tree = (await _git(where, "ls-tree", "-r", "-z", commit)).split(b"\0")
    links = [entry.decode(errors="replace").partition("\t") for entry in tree if entry.startswith(b"160000 ")]
    return code, [(path, about.split()[2]) for about, _, path in links]


async def _maybe(where: Path, *args: str) -> str:
    try:
        return (await _git(where, *args)).decode(errors="replace").strip()
    except WorkspaceError:  # git's answer "there is none"
        return ""


async def _filters(where: Path, commit: str) -> list[str]:
    """The filters set up on this runner that change this commit's files when they are checked out (Git LFS,
    git-crypt): what git itself keeps of these files, and what a build server gets, is something else."""
    found = await _maybe(where, "grep", "-h", "-o", "-E", r"filter=[A-Za-z0-9_.-]+", commit, "--", ":(glob)**/.gitattributes")
    names = sorted({line.partition("=")[2] for line in found.splitlines()})
    return [n for n in names if await _maybe(where, "config", "--get-regexp", rf"^filter\.{re.escape(n)}\.(smudge|process)$")]


async def describe(spec: BuildPlace) -> BuildDescription:
    """What a build has to find beside the commit's files. A submodule that is not checked out here is not
    named: its folder is empty there too."""
    where = clone(spec)
    try:
        code, links = await _look(where, spec.commit)
        submodules, refs = [], len(code.refs)
        todo = [(where, "", *link) for link in reversed(links)]
        while todo:
            outer, prefix, path, commit = todo.pop()
            folder = _submodule(outer, path)
            if folder is None:
                continue
            try:
                inner, deeper = await _look(folder, commit)
            except NoCommit:
                raise NotThere(f"the recorded commit of the submodule {prefix}{path} is not on the project's runner yet") from None
            except NotThere as exc:
                raise NotThere(f"submodule {prefix}{path}: {exc}") from None
            refs += len(inner.refs)
            if refs > MAX_REFS:
                raise NotThere(f"with its submodules it has more than {MAX_REFS} branches and tags")
            submodules.append(BuildSubmodule(path=prefix + path, **inner.model_dump()))
            todo += [(folder, f"{prefix}{path}/", *link) for link in reversed(deeper)]
    except NotThere as exc:
        return BuildDescription(commit=spec.commit, problem=str(exc))
    return BuildDescription(submodules=submodules, **code.model_dump())


async def pack(spec: BuildPackSpec) -> AsyncIterator[bytes]:
    """The pack, once its first bytes are there: what goes wrong before that is raised here, what goes wrong
    later breaks the stream off."""
    where = clone(spec)
    if spec.submodule:
        inner = _submodule(where, spec.submodule)
        if inner is None:
            raise NoCommit(f"The submodule {spec.submodule} is not checked out here")
        where = inner
    if (await _git(where, "rev-parse", "--is-shallow-repository")).strip() == b"true":
        raise NoCommit("The clone is shallow: its history is not complete")
    tips = list(dict.fromkeys([spec.commit, *spec.more]))
    known = await _known(where, [*tips, *spec.have])
    for tip in tips:
        if tip not in known:
            raise NoCommit(f"The commit {tip[:12]} is not in this clone")
    revs = "".join(f"{line}\n" for line in [*tips, *(f"^{c}" for c in dict.fromkeys(spec.have) if known.get(c) in ("commit", "tag"))])
    proc = await asyncio.create_subprocess_exec(
        "git", "pack-objects", "--revs", "--thin", "--stdout", "--delta-base-offset", "-q",
        cwd=str(where),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    assert proc.stdin and proc.stdout and proc.stderr
    errors = asyncio.create_task(proc.stderr.read())
    try:
        proc.stdin.write(revs.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        first = await asyncio.wait_for(proc.stdout.read(CHUNK), FIRST_BYTES_SECONDS)
        if not first:
            await proc.wait()
            raise WorkspaceError(f"git pack-objects failed: {(await errors).decode(errors='replace').strip()[-500:]}")
    except BaseException as exc:
        _kill(proc)
        errors.cancel()
        if isinstance(exc, (TimeoutError, ConnectionError, RuntimeError)):
            raise WorkspaceError("git pack-objects did not begin") from exc
        raise

    async def stream() -> AsyncIterator[bytes]:
        chunk = first
        try:
            yield heading(tips)
            while chunk:
                yield chunk
                chunk = await proc.stdout.read(CHUNK)
            if await proc.wait():
                raise WorkspaceError(f"git pack-objects failed: {(await errors).decode(errors='replace').strip()[-500:]}")
        finally:
            _kill(proc)
            errors.cancel()

    return stream()


def heading(tips: list[str]) -> bytes:
    """Before the pack: what it was made for, so that the builder can see that all of it came (store.py)."""
    return "".join([f"tips {len(tips)}\n", *(f"{tip}\n" for tip in tips)]).encode()


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
