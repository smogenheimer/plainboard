"""Received code: one bare object store per project and repository (``.objects``), filled with git packs.
The repository's submodules are in the same store.

A pack is taken in beside the store and only joins it when every object of its commits is there, so what
the store has is always complete. The git processes here read hostile data: they run as nobody, with no
configuration but ours, and never touch a working tree (checkout.py does, in a container)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import secrets
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

from plainboard_protocol.builds import MAX_OBJECTS

from . import config

HEADS = 20  # newest built commits offered as a base for the next pack
REFS_KEPT = 50
TIPS = re.compile(rb"tips (\d{1,6})\n")  # build_source.heading
PACKS_KEPT = 30  # more are put together
OPTIONS = ["-c", "pack.threads=2", "-c", "pack.windowMemory=256m", "-c", "gc.auto=0", "-c", "core.hooksPath=/dev/null"]


class BadPack(Exception):
    pass


class PackTooLarge(Exception):
    pass


class Store:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.lock = asyncio.Lock()  # receiving and putting packs together

    @property
    def objects(self) -> Path:
        return self.folder / "objects"

    def exists(self) -> bool:
        return (self.folder / "HEAD").exists()

    async def _start(self, *args: str, env: dict[str, str] | None = None, feed: bool = True) -> asyncio.subprocess.Process:
        # Not subprocess's own ``user``: uvicorn's event loop (uvloop) does not know it.
        nobody = ["setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups", "--no-new-privs"] if config.AS_ROOT else []
        return await asyncio.create_subprocess_exec(
            *nobody, "git", *OPTIONS, *args,
            cwd="/",
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": "/nonexistent",
                "LC_ALL": "C",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_DIR": str(self.folder),
                **(env or {}),
            },
            stdin=asyncio.subprocess.PIPE if feed else asyncio.subprocess.DEVNULL,  # a pipe git never reads fails when it is closed (uvloop)
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip

    async def _git(self, *args: str, stdin: str | None = None, env: dict[str, str] | None = None) -> str:
        proc = await self._start(*args, env=env, feed=stdin is not None)
        try:
            out, err = await proc.communicate(None if stdin is None else stdin.encode())
        except asyncio.CancelledError:
            _kill(proc)
            raise
        if proc.returncode:
            raise BadPack(f"git {args[0]}: {err.decode(errors='replace').strip()[-500:]}")
        return out.decode(errors="replace")

    @staticmethod
    def _refs(submodule: str) -> str:
        return f"refs/submodules/{hashlib.sha256(submodule.encode()).hexdigest()[:20]}" if submodule else "refs/builds"

    async def has(self, commits: list[str]) -> list[str]:
        """Those of these commits (or tags) that are here, with all that belongs to them."""
        if not commits or not self.exists():
            return []
        out = await self._git("cat-file", "--batch-check=%(objectname) %(objecttype)", stdin="".join(f"{c}\n" for c in commits))
        return [name for name, _, kind in (line.partition(" ") for line in out.splitlines()) if kind != "missing"]

    async def newest(self, submodule: str = "", count: int = HEADS) -> list[str]:
        if not self.exists():
            return []
        return (await self._git("for-each-ref", "--sort=-creatordate", f"--count={count}", "--format=%(objectname)", self._refs(submodule))).split()

    async def receive(self, commit: str, chunks: AsyncIterator[bytes], room: int, submodule: str = "") -> None:
        async with self.lock:
            if not self.exists():
                self.folder.mkdir(parents=True, exist_ok=True)
                if config.AS_ROOT:
                    shutil.chown(self.folder, "nobody", "nogroup")
                await self._git("init", "-q", "--bare", f"--object-format={'sha256' if len(commit) == 64 else 'sha1'}")
            incoming = self.folder / f"incoming-{secrets.token_hex(6)}"
            try:
                incoming.mkdir()
                if config.AS_ROOT:
                    shutil.chown(incoming, "nobody", "nogroup")
                await self._take(incoming, commit, chunks, room)
                await self._git("update-ref", f"{self._refs(submodule)}/{commit}", commit)
            finally:
                await asyncio.to_thread(shutil.rmtree, incoming, ignore_errors=True)
            await self._tidy(self._refs(submodule))

    async def _take(self, incoming: Path, commit: str, chunks: AsyncIterator[bytes], room: int) -> None:
        env = {"GIT_OBJECT_DIRECTORY": str(incoming), "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(self.objects)}
        tips, chunks = await _heading(chunks)
        proc = await self._start("index-pack", "--stdin", "--fix-thin", env=env)
        assert proc.stdin and proc.stdout and proc.stderr
        said = asyncio.gather(proc.stdout.read(), proc.stderr.read())
        taken = 0
        try:
            with contextlib.suppress(ConnectionError, RuntimeError):  # git gave up (uvloop: its pipe is closed): it says why
                async for chunk in chunks:
                    taken += len(chunk)
                    if taken > room:
                        raise PackTooLarge("The code does not fit within the disk limit")
                    proc.stdin.write(chunk)
                    await proc.stdin.drain()
                proc.stdin.close()
            _out, err = await said
            if await proc.wait():
                raise BadPack(f"The pack can't be read: {err.decode(errors='replace').strip()[-500:]}")
        finally:
            _kill(proc)
            said.cancel()
        try:
            await self._git("rev-list", "--objects", "--quiet", "--stdin", "--not", "--all", stdin="".join(f"{tip}\n" for tip in [commit, *tips]), env=env)
        except BadPack as exc:
            raise BadPack(f"The pack is not complete: {exc}") from exc
        files = sorted((incoming / "pack").glob("pack-*"), key=lambda p: p.suffix == ".idx")  # the index last: git finds a pack by it
        for file in files:
            os.replace(file, self.objects / "pack" / file.name)

    async def _tidy(self, own: str) -> None:
        refs = (await self._git("for-each-ref", "--sort=-creatordate", "--format=%(refname)", own)).split()
        if len(refs) > REFS_KEPT:
            await self._git("update-ref", "--stdin", stdin="".join(f"delete {ref}\n" for ref in refs[REFS_KEPT:]))
        if len(list((self.objects / "pack").glob("*.pack"))) > PACKS_KEPT:
            with contextlib.suppress(BadPack):  # only slower without; running builds find moved objects again by themselves
                await self._git("repack", "-d", "-q", "--geometric=2")


async def _heading(chunks: AsyncIterator[bytes]) -> tuple[list[str], AsyncIterator[bytes]]:
    """What the pack was made for, and the pack."""
    begun, need = b"", 12
    async for chunk in chunks:
        begun += chunk
        if (said := TIPS.match(begun)) and int(said[1]) <= MAX_OBJECTS:
            line = begun.find(b"\n", said.end()) + 1 - said.end()
            need = said.end() + int(said[1]) * line if line > 0 else said.end() + 65
        if len(begun) >= need:
            break
    tips = begun[said.end() : need].decode(errors="replace").split() if (said := TIPS.match(begun)) else []
    if any(not re.fullmatch("[0-9a-f]{40,64}", tip) for tip in tips):
        raise BadPack("The pack can't be read: what it is for is not named")

    async def rest() -> AsyncIterator[bytes]:
        yield begun[need if tips else 0 :]
        async for chunk in chunks:
            yield chunk

    return tips, rest()


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
