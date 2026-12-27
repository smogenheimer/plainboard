"""Disk: how much the builder causes, whether a build still fits, and what goes when it gets tight.

Every unit that can go by itself (a slot's folder, a project's code store and cache, a prepared image) is
in a list with its size and last use. A size is measured when something changed it, which is only after a
build, so no build waits for a scan of everything. Between two measurements the file system's free space
tells how much was written since; a measurement counts from its beginning, so what is written meanwhile shows.

What a running build uses is held and never touched; taking a unit away is one rename, so nobody waits for
the deletion either. The longest unused goes first, but a project built in the last ``ACTIVE_DAYS`` is only
cut down to its share: half of all room, divided among those projects."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from pathlib import Path

from plainboard_protocol.builds import BuilderLimits

from ..disk import sizes
from . import config

log = logging.getLogger("plainboard.builder")

GB = 1024**3
MB = 1024**2
ACTIVE_DAYS = 3
PIN_SECONDS = 15 * 60  # code that was just sent stays until its build starts
MIN_ROOM = 512 * MB  # a build needs at least this
HEADROOM = 2 * GB  # freed beyond what was short, so the next look does not clean again
RECORD_DAYS = 7
STARVED = 256 * MB  # so little free: programs fail for want of disk
SAME_ROOM = 64 * MB  # two file systems whose free space differs by less share it


class NoRoom(Exception):
    pass


class Space:
    def __init__(self, docker, instance: str) -> None:
        self.docker = docker
        self.instance = instance  # this builder's label on images
        self.limits = BuilderLimits()
        self.units: dict[str, dict] = {}  # "<project>/<repository>/<slot>", ".../.objects", "<project>/cache", "image:<tag>"
        self.holds: Counter[str] = Counter()
        self.pins: dict[str, float] = {}
        self.layers: dict[str, int] = {}  # running container -> bytes it wrote outside its mounts
        self.own_image = ""
        self.own_image_bytes = 0
        self._shared = True  # Docker's files and the builds' folders are on one file system
        self._then = [0]  # free space at the last measurement: for the builds' folders (first) and for Docker's files (last)
        self._marks: list[list[int]] = []  # the same for the measurements under way
        self._saved = ""
        self._saving: asyncio.Task | None = None
        self.lazy = False  # ZFS tells what a file takes only once it is written out, up to 5 s later: measured again then
        self._trash: set[asyncio.Task] = set()  # deletions under way
        self._changing = 0
        self._adding = 0
        self.stale = False  # a rebase was not possible: to be made up for
        self._cleaning = asyncio.Lock()

    # What is there

    def load(self) -> None:
        for name in ("projects", "builds", "trash"):
            (config.ROOT / name).mkdir(parents=True, exist_ok=True)
        config.ROOT.chmod(0o711)
        self.lazy = _file_system(config.ROOT) in ("zfs", "overlay")  # an overlay may lie on ZFS
        try:
            self.units = json.loads((config.ROOT / "usage.json").read_text())
        except (OSError, ValueError):
            self.units = {}
        try:
            self.limits = BuilderLimits.model_validate_json((config.ROOT / "limits.json").read_text())
        except (OSError, ValueError):
            pass
        there = self._on_disk()
        self.units = {k: v for k, v in self.units.items() if k in there or k.startswith("image:")}
        self._shared = _same_room()
        self.rebase()
        for path in (config.ROOT / "trash").iterdir():
            self._remove_later(path)

    def _on_disk(self) -> set[str]:
        root = config.ROOT / "projects"
        found = {str(p.relative_to(root)) for p in root.glob("*/cache")}
        for repo in root.glob("*/[0-9]*"):
            found |= {str(p.relative_to(root)) for p in repo.iterdir() if p.name != ".state"}
        return found

    async def measure_missing(self) -> None:
        """Units nobody knows the size of (the list was lost): once, after a start."""
        await self.measure([k for k in self._on_disk() if k not in self.units])
        await self.measure_images()

    def set_limits(self, limits: BuilderLimits) -> None:
        self.limits = limits
        _write(config.ROOT / "limits.json", limits.model_dump_json())

    def path(self, key: str) -> Path:
        return config.ROOT / "projects" / key

    def save(self) -> None:
        if self._saving is None:
            self._saving = asyncio.create_task(self._save())

    async def _save(self) -> None:
        """Beside everything else: on a busy disk even a small file takes a while."""
        try:
            while (text := json.dumps(self.units)) != self._saved:
                await asyncio.to_thread(_write, config.ROOT / "usage.json", text)
                self._saved = text
        except OSError as exc:  # a full disk: written with the next change
            log.warning("Could not write the list of sizes: %s", exc)
        finally:
            self._saving = None

    async def saved(self) -> None:
        if self._saving:
            await self._saving

    def used(self, key: str) -> None:
        """It is in use now: the last to go."""
        self.units.setdefault(key, {"bytes": 0, "at": 0.0})["at"] = time.time()

    def bytes_of(self, key: str) -> int:
        return self.units.get(key, {}).get("bytes", 0)

    def _set(self, key: str, size: int) -> None:
        unit = self.units.setdefault(key, {"bytes": 0, "at": time.time()})
        self._then[_where(key)] -= size - unit["bytes"]  # known now: no longer to be guessed from the free space
        unit["bytes"] = size

    async def measure(self, keys: list[str], timeout: float = 3600, urgent: bool = False) -> set[str]:
        """What was not measured in time."""
        paths = {str(self.path(k)): k for k in keys if not k.startswith("image:") and self.path(k).exists()}
        if not paths:
            return set()
        found = await asyncio.to_thread(sizes, list(paths), timeout, urgent=urgent)
        for path, (size, _newest) in found.items():
            if self.path(paths[path]).exists():
                self._set(paths[path], size)
        self.save()
        return {key for path, key in paths.items() if path not in found}

    async def measure_later(self, keys: list[str]) -> None:
        await asyncio.sleep(10)
        await self.measure(keys)

    async def measure_images(self) -> None:
        """All sizes from one list: what Docker says about a single image can be its compressed size instead."""
        images, tags = await self.docker.images(), {}
        sizes_ = {name: int(i.get("Size") or 0) for i in images for name in (i.get("Id"), *(i.get("RepoTags") or []), *(i.get("RepoDigests") or []))}
        self.own_image_bytes = sizes_.get(self.own_image, 0)
        for image in images:
            labels = image.get("Labels") or {}
            if labels.get("plainboard.builder") != self.instance:
                continue
            base = labels.get("plainboard.base") or ""
            shared = 0 if labels.get("plainboard.pulled") else sizes_.get(base) or sizes_.get(f"{base}:latest") or 0
            size = int(image.get("Size") or 0) - shared
            for tag in image.get("RepoTags") or []:
                tags[tag] = {"bytes": max(0, size), "pulled": labels.get("plainboard.base") if labels.get("plainboard.pulled") else ""}
        for key in [k for k in self.units if k.startswith("image:") and k[6:] not in tags]:
            self._set(key, 0)
            del self.units[key]
        for tag, about in tags.items():
            self._set(f"image:{tag}", about["bytes"])
            self.units[f"image:{tag}"]["pulled"] = about["pulled"]
        self.save()

    # What runs now

    def begin(self, container: str) -> None:
        if not self.layers:
            self.rebase()
        self.layers[container] = 0

    def end(self, container: str) -> None:
        self._gone(-1, self.layers.pop(container, 0))

    def set_layer(self, container: str, size: int) -> None:
        self._then[-1] -= size - self.layers[container]
        self.layers[container] = size

    @contextmanager
    def changing(self) -> Iterator[None]:
        """Something goes that is still counted, or is no longer counted and still there."""
        self._changing += 1
        try:
            yield
        finally:
            self._changing -= 1

    @contextmanager
    def adding(self) -> Iterator[None]:
        """Something comes that is counted only when all of it is there."""
        self._adding += 1
        try:
            yield
        finally:
            self._adding -= 1

    @property
    def settled(self) -> bool:
        return not self._trash and not self._changing

    def mark(self) -> list[int] | None:
        """A measurement of everything begins. Not while something is being deleted: its room, free only later, would let
        the builds write that much more than the limit."""
        self.stale = not self.settled or self._adding > 0
        if self.stale:
            return None
        self._marks.append(self._rooms())
        return self._marks[-1]

    def unmark(self, mark: list[int] | None) -> None:
        self._marks = [m for m in self._marks if m is not mark]

    def rebase(self, mark: list[int] | None = None) -> None:
        """Everything is measured: what was written since the mark (now, without one) shows in the free space."""
        mark = mark or self.mark()
        if mark and any(m is mark for m in self._marks):  # else a later measurement was faster
            while self._marks.pop(0) is not mark:
                pass
            self._then = mark

    def _gone(self, where: int, size: int) -> None:
        """No longer counted: still written until the disk has it back."""
        for rooms in (self._then, *self._marks):
            rooms[where] += size

    async def flush(self) -> None:
        """From here on the sizes and the free space tell all that was written."""
        if self.lazy:
            await asyncio.to_thread(_write_out)

    # How much is left

    def free(self) -> int:
        """On the fuller of the two file systems: the builds' folders and Docker's."""
        return min(self._rooms())

    def _rooms(self) -> list[int]:
        return [_free(config.ROOT)] if self._shared else [_free(config.ROOT), _free(Path("/"))]  # "/": this container's own files

    def written(self) -> int:
        """Since the last measurement, by whomever."""
        now = self._rooms()
        if self.settled:  # room that others gave back, or that came late, is no credit
            self._then = [max(then, free) for then, free in zip(self._then, now, strict=True)]
        return sum(max(0, then - free) for then, free in zip(self._then, now, strict=True))

    def known(self) -> int:
        records = sum(_blocks(p) for p in (config.ROOT / "builds").glob("*/output")) + sum(_blocks(p) for p in (config.ROOT / "builds").glob("*/results/archive"))
        return sum(u["bytes"] for u in self.units.values()) + sum(self.layers.values()) + records + self.own_image_bytes

    def total_used(self) -> int:
        """Everything the builder causes; while builds run, with what was written since the last measurement."""
        return self.known() + (self.written() if self.layers else 0)

    def room(self) -> int:
        """Bytes that may still be written; below zero: over the limit."""
        room = self.free() - int(self.limits.disk_free_gb * GB)
        if self.limits.disk_max_gb is not None:
            room = min(room, int(self.limits.disk_max_gb * GB) - self.total_used())
        return room

    async def ensure(self, need: int) -> None:
        need = max(need, MIN_ROOM)
        if (short := need - self.room()) > 0:
            await self.clean(short)
            if (room := self.room()) < need:
                raise NoRoom(f"The disk limit leaves {max(0, room) / GB:.1f} GB, it needs {need / GB:.1f} GB")

    # Making room

    def _candidates(self) -> list[str]:
        now = time.time()
        self.pins = {k: until for k, until in self.pins.items() if until > now}
        return sorted((k for k in self.units if not self.holds[k] and k not in self.pins and self.bytes_of(k) > 0), key=lambda k: self.units[k]["at"])

    async def clean(self, short: int) -> int:
        """Free ``short`` bytes and some more, as far as unused things and the projects' shares allow; the bytes freed."""
        async with self._cleaning:
            wanted, freed = short + HEADROOM, 0
            by_project: Counter[str] = Counter()
            active = set()
            for key, unit in self.units.items():
                by_project[_project(key)] += unit["bytes"]
                if unit["at"] > time.time() - ACTIVE_DAYS * 86400:
                    active.add(_project(key))
            share = max(0, self.total_used() - self.own_image_bytes + self.room()) // 2 // max(1, len(active))  # of what may be used, not of what is
            waiting = []
            for key in self._candidates():
                if freed >= wanted:
                    break
                project = _project(key)
                if project in active and by_project[project] <= share:
                    continue
                size = self.bytes_of(key)
                by_project[project] -= size
                freed += size
                log.info("Making room: %s (%.1f GB, unused for %.1f h)", key, size / GB, (time.time() - self.units[key]["at"]) / 3600)
                waiting.append(self._drop(key))
            await asyncio.gather(*waiting)
            self.save()
            return freed

    def _drop(self, key: str):
        """Takes a unit away, before the first await: from here on nobody can begin to use it."""
        unit = self.units.pop(key)
        self.pins.pop(key, None)
        self._gone(_where(key), unit["bytes"])
        if key.startswith("image:"):
            return asyncio.shield(self._delete(self._remove_image(key[6:], unit.get("pulled") or "")))
        path = self.path(key)
        gone = [self._to_trash(path)]
        if key.count("/") == 2 and not path.name.startswith("."):  # a slot
            gone.append(self._to_trash(path.parent / ".state" / path.name))
        return asyncio.gather(*(asyncio.shield(task) for task in gone if task))

    async def _remove_image(self, tag: str, pulled: str) -> None:
        await self.docker.remove_image(tag)
        if pulled and not any(u.get("pulled") == pulled for u in self.units.values()):
            await self.docker.remove_image(pulled)

    def _to_trash(self, path: Path) -> asyncio.Task | None:
        target = config.ROOT / "trash" / secrets.token_hex(8)
        try:
            os.rename(path, target)
        except FileNotFoundError:
            return None
        return self._remove_later(target)

    def _remove_later(self, path: Path) -> asyncio.Task:
        return self._delete(asyncio.to_thread(_remove, path))

    def _delete(self, work: Coroutine) -> asyncio.Task:
        task = asyncio.create_task(work)
        self._trash.add(task)
        task.add_done_callback(self._trash.discard)
        return task

    async def discard(self, path: Path) -> None:
        if (task := self._to_trash(path)) is not None:
            await asyncio.shield(task)

    async def drop_project(self, project: int) -> None:
        keys = [k for k in self.units if _project(k) == str(project)]
        await asyncio.gather(*(self._drop(k) for k in keys))
        await self.discard(config.ROOT / "projects" / str(project))
        self.save()


def _project(key: str) -> str:
    return key.removeprefix("image:plainboard-build:p").partition("-")[0] if key.startswith("image:") else key.partition("/")[0]


def _where(key: str) -> int:
    return -1 if key.startswith("image:") else 0


def _free(path: Path) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def _same_room() -> bool:
    own, docker = os.statvfs(config.ROOT), os.statvfs("/")
    return own.f_blocks * own.f_frsize == docker.f_blocks * docker.f_frsize or abs(_free(config.ROOT) - _free(Path("/"))) < SAME_ROOM


def _write_out() -> None:
    """Asked for the holes of a file just written, ZFS writes out everything first (a sync only fills its log)."""
    try:
        with tempfile.TemporaryFile(dir=config.ROOT, buffering=0) as fh:
            fh.write(os.urandom(4096))
            os.lseek(fh.fileno(), 0, os.SEEK_HOLE)
    except OSError as exc:  # a full disk
        log.warning("Could not have the disk written out: %s", exc)


def _file_system(path: Path) -> str:
    """The kind of file system the path is on, e.g. ext4."""
    best, kind = "", ""
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return ""
    for line in lines:
        about, _, source = line.partition(" - ")
        at = about.split()[4]
        if (at == "/" or str(path) == at or str(path).startswith(at + "/")) and len(at) >= len(best):
            best, kind = at, source.split()[0]
    return kind


def _blocks(path: Path) -> int:
    try:
        return path.lstat().st_blocks * 512
    except OSError:
        return 0


def _remove(path: Path) -> None:
    def again(function, name, _exc):
        try:
            os.chmod(os.path.dirname(name), 0o700)
            os.chmod(name, 0o700, follow_symlinks=False) if not os.path.islink(name) else None
            function(name)
        except (OSError, NotImplementedError):
            log.warning("Could not delete %s", name)

    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, onexc=again)
    else:
        path.unlink(missing_ok=True)


def _write(path: Path, text: str) -> None:
    fresh = path.with_name(f".{path.name}.tmp")
    fd = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w") as fh:
        fh.write(text)
    os.replace(fresh, path)
