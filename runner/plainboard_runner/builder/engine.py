"""Builds: one container each, from the code it was sent to the result it reports.

The record of a build (``builds/<id>/record.json``) and its container's labels are the truth, not this
process: a builder that starts again (an update, a crash) finds the containers that run on, their output
(a file they write themselves) and their end. A container that ended without writing an exit code was ended
from outside (Docker or the machine restarted): that says nothing about the code."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import secrets
import socket
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from plainboard_protocol.builds import BuildEnd, BuilderLimits, BuilderStatus, BuildHeads, BuildsKnown, BuildSpec, BuildState

from .. import build_command
from . import checkout, config, output, results
from .docker import Docker, DockerAway, DockerError
from .images import Ended, Images, SetupFailed
from .space import GB, MB, MIN_ROOM, PIN_SECONDS, RECORD_DAYS, STARVED, NoRoom, Space, _write
from .store import Store

log = logging.getLogger("plainboard.builder")

POLL_SECONDS = 1.0
STATS_SECONDS = 3.0
STOP_GRACE_SECONDS = 10
CHECKOUT_SECONDS = 1800
RESULTS_SECONDS = 1800
DOCKER_AWAY_SECONDS = 300  # Docker restarts (an update): builds are waited for this long
MEASURE_SECONDS = 20  # at most, while the disk is tight
REMEASURE_SECONDS = 120  # running builds' folders, at the earliest
SOON_SECONDS = 5  # the same when the last one fell into a deletion, or more was written since than there is room
LOOK_SECONDS = 0.05  # between two looks at the free space when little is left
PAUSE_SECONDS = 0.2  # until Docker has paused a container, as long as it is not known
MOST_PAUSE = 0.5  # what takes longer is a container that waits for the disk itself and does not write
MOST_MARGIN = 2 * GB  # stopped so far before the limit at most, when it is written very fast
FASTEST = 10 * GB  # a second, faster than disks are: the less room, the sooner the next look
LAZY_ROOM = 8 * GB  # with less than this ZFS is made to write out again and again
LEAVE_SECONDS = 30  # what is being stopped or deleted is waited for before another build is judged
TEST_AGAIN_SECONDS = 60
MIN_GROWTH = 32 * MB  # a build that wrote less is not the one that fills the disk
PIDS = 8192

# Caches whose tools share them safely between builds that run at once, in containers of their own.
CACHES = {
    "npm_config_cache": "npm",
    "YARN_CACHE_FOLDER": "yarn",
    "PIP_CACHE_DIR": "pip",
    "UV_CACHE_DIR": "uv",
    "GOMODCACHE": "go-mod",
    "GOCACHE": "go-build",
    "CARGO_HOME": "cargo",
    "SCCACHE_DIR": "sccache",
    "CCACHE_DIR": "ccache",
    "BUN_INSTALL_CACHE_DIR": "bun",
    "DENO_DIR": "deno",
    "NUGET_PACKAGES": "nuget",
    "COMPOSER_CACHE_DIR": "composer",
}
# Gradle tells another process over the network to release a lock, which never reaches another container; Maven has
# no locks. So one for each slot.
SLOT_CACHES = {"GRADLE_USER_HOME": "gradle", "MAVEN_ARGS": "maven"}

# The output goes to a file of ours. On a stop the whole group gets the signal (tini) and may finish; the
# exit code is only written when the command ended by itself.
RUN = r"""
unset TINI_KILL_PROCESS_GROUP
exec </dev/null >>/plainboard/output 2>&1
trap 'stopped=1' TERM
if [ ! -w "$HOME" ]; then HOME=/tmp/home; export HOME; mkdir -p "$HOME"; fi
if [ -z "$BASH_ENV" ] && [ -f "$HOME/.profile" ]; then . "$HOME/.profile"; fi
for own in "$HOME/.cargo/config.toml:$CARGO_HOME" "$HOME/.gradle/gradle.properties:$GRADLE_USER_HOME"; do
  if [ -f "${own%%:*}" ] && [ -n "${own#*:}" ]; then mkdir -p "${own#*:}" && cp -f "${own%%:*}" "${own#*:}/"; fi
done
if [ -z "$RUSTC_WRAPPER" ] && command -v sccache >/dev/null 2>&1; then export RUSTC_WRAPPER=sccache; fi
# Only where it is used: npm warns about a setting that is not its own.
if [ -f pnpm-lock.yaml ]; then export npm_config_store_dir=/plainboard/cache/pnpm pnpm_config_store_dir=/plainboard/cache/pnpm; fi
# Without a sign-in here: when git asks for one that is noted, by the last helpers git takes for it (the project's own go first).
if noted=$(mktemp -d 2>/dev/null); then
  printf '#!/bin/sh\n: >"%s/asked"\nexit 1\n' "$noted" >"$noted/ask"
  printf '#!/bin/sh\nssh "$@"\ncode=$?\n[ "$code" != 255 ] || : >"%s/asked"\nexit "$code"\n' "$noted" >"$noted/ssh"
  chmod 755 "$noted" "$noted/ask" "$noted/ssh"
  export SSH_ASKPASS="${SSH_ASKPASS:-$noted/ask}" GIT_SSH="${GIT_SSH:-$noted/ssh}"
fi
shell=sh; command -v bash >/dev/null 2>&1 && shell=bash
[ -z "$stopped" ] || exit 143
if [ -z "$2" ] || { mkdir -p -- "$2" && cd -- "$2"; }; then "$shell" -c "$1"; else false; fi
code=$?
said=$code
[ -z "$noted" ] || { [ "$code" != 0 ] && [ -e "$noted/asked" ] && said="$code access"; rm -rf "$noted"; }
[ -n "$stopped" ] || echo "$said" >/plainboard/exit
exit "$code"
"""

SCRIPT = r"""
exec </dev/null >>/plainboard/output 2>&1
python3 -I -c "$1" "$2" </plainboard/code
code=$?
echo "$code" >/plainboard/exit
exit "$code"
"""


# As on the project's runner, where checks that make commits find an author too.
GIT = {"GIT_TERMINAL_PROMPT": "0", **{f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "PlainBoard"), ("EMAIL", "build@plainboard.invalid"))}}


class Missing(Exception):
    """The code of a build is not here (any more)."""


class Away(Exception):
    """Nothing more is known about the build: end ``lost``."""


@dataclass
class Build:
    spec: BuildSpec
    folder: Path
    state: BuildState = field(default_factory=lambda: BuildState(phase="preparing"))
    want: tuple[BuildEnd, str] | None = None  # why it is being stopped
    base: dict[str, int] = field(default_factory=dict)  # sizes before it began
    task: asyncio.Task | None = None
    container: str = ""  # while it runs
    begun: bool = False  # its task runs: one cancelled before that would never say its end
    starved: bool = False  # the disk was full while it ran
    saving: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def output(self) -> Path:
        return self.folder / "output"

    @property
    def slots(self) -> list[str]:
        return sorted(f"{self.spec.project}/{s.repository}/{self.spec.slot}" for s in self.spec.sources)

    @property
    def uses(self) -> list[str]:
        """What must not go while it runs."""
        return [*self.slots, f"{self.spec.project}/cache", *(_store_key(self.spec.project, s.repository) for s in self.spec.sources)]

    async def save(self, state: BuildState | None = None) -> None:
        state = state or self.state
        spec = self.spec
        if state.phase == "ended":  # no secrets longer than needed, and what only the checkout reads is long
            spec = spec.model_copy(update={"env": {}, "sources": [s.model_copy(update={"refs": {}, "submodules": []}) for s in spec.sources]})
        text = json.dumps({"spec": spec.model_dump(), "state": state.model_dump(), "want": self.want, "base": self.base})
        try:
            async with self.saving:  # in their order
                await asyncio.to_thread(_write, self.folder / "record.json", text)
        except OSError as exc:  # a full disk: the build goes on, only a restarted builder would not know the latest
            log.warning("Could not write the record of build %s: %s", self.spec.id, exc)


@dataclass
class Running:
    """A container that may fill the disk."""

    base: dict[str, int]  # the units it writes to, with their sizes before
    build: Build | None = None
    cut: bool = False  # stopped for want of disk
    halt: bool = False  # it is to stand still
    frozen: bool = False  # it does
    switch: asyncio.Task | None = None  # from one to the other
    stubborn: bool = False  # Docker could not pause it
    pull: asyncio.Task | None = None  # no container: an image that is being pulled

    @property
    def leaves(self) -> bool:
        return self.cut or bool(self.build and self.build.want)


def _store_key(project: int, repository: int) -> str:
    return f"{project}/{repository}/.objects"


def own_container() -> str:
    """This process's container: by the files Docker mounts into it, else by the host name it gives."""
    with suppress(OSError):
        if found := re.search(r"/containers/([0-9a-f]{64})/", Path("/proc/self/mountinfo").read_text()):
            return found[1]
    return socket.gethostname()


def _when(text: str) -> float | None:
    if not text or text.startswith("0001"):
        return None
    return datetime.fromisoformat(re.sub(r"\.(\d{1,6})\d*", r".\1", text).replace("Z", "+00:00")).timestamp()


class Engine:
    def __init__(self, docker: Docker) -> None:
        self.docker = docker
        config.ROOT.mkdir(parents=True, exist_ok=True)
        self.instance = self._identity()
        self.space = Space(docker, self.instance)
        self.images = Images(self)
        self.own_image = ""
        self.builds: dict[str, Build] = {}
        self.problem = "The self-test has not run yet"
        self._tested = 0.0
        self._info: dict = {}
        self._ready = asyncio.Event()  # Docker answers, leftovers of the former process are gone
        self._running: dict[str, Running] = {}
        self._slot_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._network_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._stores: dict[str, Store] = {}
        self._testing = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._measured, self._measure_took = 0.0, 0.0
        self._measuring: asyncio.Task | None = None
        self._deciding: asyncio.Task | None = None
        self._flushing: asyncio.Task | None = None
        self._tolerated = 0  # so far below zero may the room be without another decision
        self._pause_took = PAUSE_SECONDS
        self._speed = 0.0  # bytes a second that are written now
        self._seen: tuple[float, int] | None = None  # the last look: when, free space
        self._share = 1.0  # how much of that is the builds', by the last decision
        self._margin = 0  # what they still write until all containers stand still

    @staticmethod
    def _identity() -> str:
        """Several builders on one machine (each with a folder of its own) never touch each other's containers."""
        path = config.ROOT / "builder-id"
        if not path.exists():
            _write(path, secrets.token_hex(6))
        return path.read_text().strip()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # Start and end of this process

    def begin(self) -> None:
        """Reads what the former process left; from here on every build is known, whether Docker answers or not."""
        self.space.load()
        for folder in (config.ROOT / "builds").iterdir():
            try:
                record = json.loads((folder / "record.json").read_text())
                build = Build(BuildSpec.model_validate(record["spec"]), folder, BuildState.model_validate(record["state"]), tuple(record["want"]) if record["want"] else None, record["base"])
            except (OSError, ValueError, KeyError, TypeError):
                self._spawn(self.space.discard(folder))
                continue
            self.builds[build.spec.id] = build
            if build.state.phase != "ended":
                build.task = self._spawn(self._run(build))
        self._spawn(self._prepare_docker())
        self._spawn(self._watch())
        self._spawn(self._forget_old())

    async def close(self) -> None:
        """The builds' containers go on."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.space.saved()
        await self.docker.aclose()

    async def _prepare_docker(self) -> None:
        while True:
            try:
                await self._look_at_docker()
                keep = {self._name(b) for b in self.builds.values() if b.state.phase != "ended"}
                for found in await self.docker.containers(f"plainboard.builder={self.instance}"):
                    if not any(name.lstrip("/") in keep for name in found.get("Names") or []):
                        await self.docker.remove(found["Id"])
                break
            except DockerError as exc:
                self.problem = str(exc)
                await asyncio.sleep(2)
        self._ready.set()
        with suppress(DockerError):
            await self.space.measure_missing()
        await self.test()

    async def _look_at_docker(self) -> dict:
        self._info = await self.docker.info()
        own = await self.docker.inspect(own_container())
        if own is None:
            raise DockerError(0, "The builder does not find its own container in Docker: is it started with the compose file, and the socket this machine's Docker?")
        self.own_image = self.space.own_image = own["Image"]
        await self.space.measure_images()
        return own

    async def test(self) -> None:
        """Whether builds can run here: Docker, the folder both sides see under the same path, a tiny container, disk."""
        async with self._testing:
            self._tested = time.monotonic()
            folder = config.ROOT / "builds" / f"test-{secrets.token_hex(6)}"
            try:
                own = await self._look_at_docker()
                root = str(config.ROOT)
                mounts = own.get("Mounts") or []
                if not any(m.get("Source") == m.get("Destination") and (root + "/").startswith(m["Destination"].rstrip("/") + "/") for m in mounts):
                    raise DockerError(0, f"{root} must be mounted under the same path on the server and in the builder's container")
                spec = self.container(0, "test", self.own_image, ["/bin/sh", "-c", "echo works >/plainboard/output; echo 0 >/plainboard/exit"], await asyncio.to_thread(self.log_files, folder), memory_mb=256)
                container, ended = await self.run_to_end(0, spec, folder, 60, [])
                await self.docker.remove(container)
                if ended is None or ended.code or ended.killed or (folder / "output").read_text() != "works\n":
                    raise DockerError(0, "A test container did not run as it should")
                if self.space.room() <= 0:
                    await self.space.clean(-self.space.room())
                self.problem = "" if self.space.room() > 0 else "The disk limit is reached and nothing unused is left to delete"
            except (DockerError, NoRoom, OSError) as exc:
                self.problem = str(exc)[:1000]
                log.warning("Self-test: %s", self.problem)
            finally:
                await self.space.discard(folder)

    async def _forget_old(self) -> None:
        while True:
            for build in list(self.builds.values()):
                if build.state.phase == "ended" and (build.state.finished_at or 0) < time.time() - RECORD_DAYS * 86400:
                    await self.forget(build.spec.id)
            await asyncio.sleep(3600)

    # What the app asks

    def status(self) -> BuilderStatus:
        if self.problem and self._ready.is_set() and time.monotonic() - self._tested > TEST_AGAIN_SECONDS and not self._testing.locked():
            self._spawn(self.test())
        st = os.statvfs(config.ROOT)
        warm: dict[int, list[str]] = defaultdict(list)
        for key in self.space.units:
            project, _, rest = key.partition("/")
            slot = rest.partition("/")[2]
            if project.isdigit() and slot and not slot.startswith(".") and slot not in warm[int(project)]:
                warm[int(project)].append(slot)
        return BuilderStatus(
            ready=not self.problem,
            problem=self.problem,
            arch=str(self._info.get("Architecture") or os.uname().machine),
            cpus=int(self._info.get("NCPU") or os.cpu_count() or 1),
            memory_mb=int(self._info.get("MemTotal") or 0) // MB,
            disk_total_gb=round(st.f_blocks * st.f_frsize / GB, 1),
            disk_free_gb=round(self.space.free() / GB, 1),
            disk_used_gb=round(self.space.total_used() / GB, 1),
            warm={project: slots for project, slots in warm.items() if slots},
        )

    def set_limits(self, limits: BuilderLimits) -> None:
        if limits != self.space.limits:
            self.space.set_limits(limits)
            self._tested = 0.0 if self.problem else self._tested

    def store(self, project: int, repository: int) -> Store:
        key = _store_key(project, repository)
        if key not in self._stores:
            self._stores[key] = Store(self.space.path(key))
        return self._stores[key]

    def _pin(self, project: int, repository: int) -> None:
        self.space.pins[_store_key(project, repository)] = time.time() + PIN_SECONDS

    async def heads(self, project: int, repository: int, commits: list[str], submodule: str = "") -> BuildHeads:
        store = self.store(project, repository)
        self._pin(project, repository)  # what it says it has stays until the build is here
        return BuildHeads(have=list(dict.fromkeys([*await store.has(commits), *await store.newest(submodule)])))

    async def receive(self, project: int, repository: int, commit: str, chunks: AsyncIterator[bytes], submodule: str = "") -> None:
        key = _store_key(project, repository)
        self.space.holds[key] += 1
        try:
            await self._make_room(0)
            with self.space.adding():
                await self.store(project, repository).receive(commit, chunks, self.space.room(), submodule)
                self.space.used(key)
                self._pin(project, repository)
                await self.space.measure([key])
        finally:
            self.space.holds[key] -= 1

    async def start(self, spec: BuildSpec) -> BuildState:
        if spec.id in self.builds:
            return self.state(spec.id)
        for source in spec.sources:
            wanted = {x for code in (source, *source.submodules) for x in code.wanted()}
            if missing := wanted.difference(await self.store(spec.project, source.repository).has(sorted(wanted))):
                raise Missing(f"The commit {min(missing)[:12]} of repository {source.repository} is not here: send it (again)")
        if spec.id not in self.builds:
            folder = config.ROOT / "builds" / spec.id
            await asyncio.to_thread(self.log_files, folder)
            build = self.builds[spec.id] = Build(spec, folder)
            await build.save()
            build.task = self._spawn(self._run(build))
        return self.state(spec.id)

    def state(self, build_id: str) -> BuildState:
        build = self.builds[build_id]
        return build.state.model_copy(update={"output_bytes": output.length(build.output, build.state.phase == "ended")})

    def known(self) -> BuildsKnown:
        return BuildsKnown(builds={build_id: self.state(build_id) for build_id in self.builds})

    def read_results(self, build_id: str, offset: int, limit: int) -> bytes:
        try:
            with (self.builds[build_id].folder / "results" / "archive").open("rb") as fh:
                fh.seek(offset)
                return fh.read(limit)
        except FileNotFoundError:
            return b""

    def read_output(self, build_id: str, offset: int, limit: int) -> bytes:
        build = self.builds[build_id]
        return output.read(build.output, build.state.phase == "ended", offset, limit)

    def stop(self, build_id: str, end: BuildEnd = "stopped", detail: str = "Stopped", grace: int = STOP_GRACE_SECONDS) -> bool:
        build = self.builds[build_id]
        if build.state.phase == "ended" or build.want:
            return False
        build.want = (end, detail)
        self._spawn(build.save())
        if build.container:
            self._spawn(self._stop_container(build.container, grace))
        elif build.task and build.begun:
            build.task.cancel()
        return True

    async def _stop_container(self, container: str, grace: int) -> None:
        while True:
            try:
                return await (self.docker.stop(container, grace) if grace else self.docker.kill(container))
            except DockerAway:
                await asyncio.sleep(2)
            except DockerError as exc:
                log.warning("Could not stop %s: %s", container[:12], exc)
                return

    async def _remove_container(self, name: str) -> None:
        """Docker did not answer when the build ended: its container may still run."""
        while True:
            await asyncio.sleep(10)
            with suppress(DockerError):
                return await self.docker.remove(name)

    async def forget(self, build_id: str) -> None:
        build = self.builds.get(build_id)
        if build is None:
            return
        self.stop(build_id, grace=2)
        if build.task:
            await asyncio.wait([build.task])
        if self.builds.pop(build_id, None):
            await self.space.discard(build.folder)

    async def forget_project(self, project: int) -> None:
        await asyncio.gather(*(self.forget(b.spec.id) for b in list(self.builds.values()) if b.spec.project == project))
        for key in [k for k in self._stores if k.startswith(f"{project}/")]:
            async with self._stores[key].lock:  # a pack that is just coming in
                self._stores.pop(key, None)
        await self.space.drop_project(project)
        async with self._network_locks[project]:
            await self.docker.remove_network(self._network(project))

    # Containers

    def _network(self, project: int) -> str:
        return f"plainboard-{self.instance}-p{project}"

    def _name(self, build: Build) -> str:
        return f"plainboard-build-{self.instance}-{build.spec.id}"

    def log_files(self, folder: Path) -> list[dict]:
        """The files a container writes its output and exit code to, as mounts: single files, so it can't put a link there."""
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
        mounts = []
        for name in ("output", "exit"):
            path = folder / name
            path.touch()
            self._give(path)
            mounts.append(_mount(path, f"/plainboard/{name}"))
        return mounts

    @staticmethod
    def _give(path: Path) -> Path:
        """To the builds' user."""
        if config.AS_ROOT:
            os.chown(path, config.BUILD_UID, config.BUILD_UID, follow_symlinks=False)
        return path

    def _folder(self, path: Path) -> Path:
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)  # two builds of a project may make its cache folder at once
            self._give(path)
        return path

    def container(self, project: int, kind: str, image: str, command: list[str], mounts: list[dict], *, memory_mb: int, network: bool = False) -> dict:
        """What all our containers have in common: no root, no rights to gain, no socket, only the given mounts."""
        limits = self.space.limits
        if limits.memory_mb:
            memory_mb = min(memory_mb, limits.memory_mb)
        host: dict = {
            "Mounts": mounts,
            "Memory": memory_mb * MB,
            "MemorySwap": memory_mb * MB,
            "PidsLimit": PIDS,
            "CpuShares": 1024,
            "NetworkMode": self._network(project) if network else "none",
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "Init": True,
            "LogConfig": {"Type": "none", "Config": {}},
            "ShmSize": 1024 * MB,
            "OomScoreAdj": 500,  # before the server's own services
        }
        if limits.cpus:
            # The same CPUs for all builds together, so that their sum keeps the limit and tools see the right number.
            cpus = sorted(os.sched_getaffinity(0))[: math.ceil(limits.cpus)]
            host["CpusetCpus"] = ",".join(map(str, cpus))
            host["NanoCpus"] = int(min(limits.cpus, len(cpus)) * 1e9)
        return {
            "Image": image,
            "Entrypoint": command[:1],
            "Cmd": command[1:],
            "User": f"{config.BUILD_UID}:{config.BUILD_UID}",
            "WorkingDir": "/tmp",
            "StopSignal": "SIGTERM",
            "Env": [f"HOME={config.HOME}"],
            "Labels": {"plainboard.builder": self.instance, "plainboard.kind": kind, "plainboard.project": str(project), "plainboard.build": ""},
            "Healthcheck": {"Test": ["NONE"]},
            "HostConfig": host,
        }

    async def _launch(self, project: int, name: str, spec: dict) -> str:
        if spec["HostConfig"]["NetworkMode"] == "none":
            container = await self.docker.create(name, spec)
            await self.docker.start(container)
            return container
        async with self._network_locks[project]:  # the last build's end removes the network
            await self.docker.ensure_network(self._network(project), {"plainboard.builder": self.instance})
            container = await self.docker.create(name, spec)
            await self.docker.start(container)
            return container

    async def _drop_network(self, project: int) -> None:
        """Docker has room for some thirty networks: only projects that build have one."""
        async with self._network_locks[project]:
            with suppress(DockerError):
                await self.docker.remove_network(self._network(project))

    def _ended(self, about: dict, folder: Path) -> Ended:
        state = about["State"]
        return Ended(int(state.get("ExitCode") or 0), not _text(folder / "exit"), bool(state.get("OOMKilled")))

    async def run_to_end(self, project: int, spec: dict, folder: Path, seconds: float, keys: list[str]) -> tuple[str, Ended | None]:
        """A container of the builder's own work; the caller removes it. ``None``: it did not end in time and was stopped.
        ``keys``: the units it writes to."""
        name = f"plainboard-{spec['Labels']['plainboard.kind']}-{self.instance}-{secrets.token_hex(6)}"
        container = ""
        try:
            container = await self._launch(project, name, spec)
            running = self._running[container] = Running({k: self.space.bytes_of(k) for k in keys})
            self.space.begin(container)
            deadline, pause = time.monotonic() + seconds, 0.05
            while True:
                about = await self.docker.inspect(container)
                if about is None:
                    raise DockerError(0, "The container is gone")
                running.frozen |= bool(about["State"].get("Paused")) and not running.switch
                if about["State"]["Status"] in ("exited", "dead"):
                    if running.cut:
                        raise NoRoom("The server's disk limit was reached while the build was prepared")
                    return container, self._ended(about, folder)
                if time.monotonic() > deadline:
                    await self.docker.stop(container, 2)
                    return container, None
                await asyncio.sleep(pause)
                pause = min(pause * 1.5, POLL_SECONDS)
        except BaseException:
            await self.docker.remove(container or name)
            raise
        finally:
            self._running.pop(container, None)
            self.space.end(container)

    # One build

    async def _run(self, build: Build) -> None:
        spec, held, build.begun = build.spec, build.uses, True
        for key in held:
            self.space.holds[key] += 1
        locks = [self._slot_locks[key] for key in build.slots]
        taken = []
        try:
            for lock in locks:  # sorted: two builds never wait for each other
                await lock.acquire()
                taken.append(lock)
            await self._begin_and_follow(build)
        except asyncio.CancelledError:
            if build.want is None:  # the builder itself ends: the build goes on
                raise
            await self._finish(build, *build.want)
        except NoRoom as exc:
            await self._finish(build, "disk", str(exc))
        except SetupFailed as exc:
            with build.output.open("ab") as fh:
                fh.write(exc.output)
            await self._finish(build, "environment", str(exc))
        except MemoryError as exc:
            await self._finish(build, "memory", str(exc))
        except (DockerError, Away, OSError) as exc:
            full = "no space left" in str(exc).lower()
            await self._finish(build, "disk" if full else "lost", str(exc)[:1000])
        except Exception as exc:
            log.exception("Build %s", spec.id)
            await self._finish(build, "lost", f"{type(exc).__name__}: {exc}"[:1000])
        finally:
            for lock in taken:
                lock.release()
            for key in held:
                self.space.holds[key] -= 1

    def _tell(self, build: Build, detail: str) -> None:
        build.state = build.state.model_copy(update={"detail": detail})

    async def _begin_and_follow(self, build: Build) -> None:
        if not self._ready.is_set():
            self._tell(build, "Waits for Docker")
            await self._ready.wait()
        name = self._name(build)
        about = await self.docker.inspect(name)
        if about is not None and about["State"]["Status"] != "created":  # of the former process
            await self._follow(build, about["Id"])
            return
        if about is not None:
            await self.docker.remove(about["Id"])
        elif build.state.phase == "running":
            raise Away("Its container is gone")
        if build.want:
            await self._finish(build, *build.want)
            return
        await self._follow(build, await self._begin(build, name))

    async def _begin(self, build: Build, name: str) -> str:
        spec, space = build.spec, self.space
        self._tell(build, "Making room")
        await self._make_room(spec.disk_mb * MB)
        image = await self.images.ensure(spec.project, spec.environment, spec.memory_mb, lambda detail: self._tell(build, detail))
        held = f"image:{image}"
        space.holds[held] += 1
        try:
            space.used(held) if held in space.units else None
            for key in build.uses:
                space.used(key)
            build.base = {key: space.bytes_of(key) for key in (*build.slots, f"{spec.project}/cache")}
            self._tell(build, "Checking out the code")
            await self._checkout(build)
            space.save()
            mounts = [_mount(build.output, "/plainboard/output"), _mount(build.folder / "exit", "/plainboard/exit")]
            mounts.append(_mount(await asyncio.to_thread(self._folder, space.path(f"{spec.project}/cache")), "/plainboard/cache"))
            for source in spec.sources:
                mounts.append(_mount(space.path(f"{spec.project}/{source.repository}/{spec.slot}"), f"/build/{source.folder}"))
                mounts.append(_mount(self.store(spec.project, source.repository).objects, f"/plainboard/git/{source.repository}", read_only=True))
            command = build.folder / build_command.NAME  # a project's script may use it: there it only runs what it is given
            command.write_text(build_command.wrapper())
            command.chmod(0o755)
            mounts.append(_mount(command, f"/usr/local/bin/{build_command.NAME}", read_only=True))
            config_ = self.container(spec.project, "build", image, ["/bin/sh", "-c", RUN, "build", spec.command, spec.subdir], mounts, memory_mb=spec.memory_mb, network=True)
            config_["WorkingDir"] = f"/build/{spec.cwd}"
            caches = {k: f"/plainboard/cache/{v}" for k, v in CACHES.items()} | {k: f"/plainboard/cache/{v}/{spec.slot}" for k, v in SLOT_CACHES.items()}
            caches["MAVEN_ARGS"] = f"-Dmaven.repo.local={caches['MAVEN_ARGS']}"
            env = {"HOME": config.HOME, **caches, **GIT, **spec.env, "PLAINBOARD_BUILD": spec.id, "TINI_KILL_PROCESS_GROUP": "1"}
            config_["Env"] = [f"{k}={v}" for k, v in env.items()]
            config_["Labels"]["plainboard.build"] = spec.id
            host = config_["HostConfig"]
            host["CpuShares"] = max(2, spec.cpu_weight * 1024 // 100)
            if spec.cpus:
                host["NanoCpus"] = min(host.get("NanoCpus") or 1 << 62, int(min(spec.cpus, os.cpu_count() or 1) * 1e9))
            self._tell(build, "Starting")
            await build.save()
            try:
                return await self._launch(spec.project, name, config_)
            except DockerAway:
                raise
            except DockerError as exc:
                if spec.environment.image and exc.status != 404 and "no space left" not in str(exc).lower():
                    raise SetupFailed(f"A container of the image {spec.environment.image} does not start: {exc}") from exc
                raise
        finally:
            space.holds[held] -= 1  # from here on its container keeps the image

    async def _checkout(self, build: Build) -> None:
        spec, space = build.spec, self.space
        folder = build.folder / "checkout"
        mounts, places = await asyncio.to_thread(self.log_files, folder), []
        for source in spec.sources:
            own = space.path(f"{spec.project}/{source.repository}")
            tree, state = await asyncio.to_thread(lambda: [self._folder(p) for p in (own / spec.slot, own / ".state" / spec.slot)])
            one = {"tree": f"/build/{source.folder}", "state": f"/plainboard/state/{source.repository}", "objects": f"/plainboard/git/{source.repository}"}
            mounts += [_mount(tree, one["tree"]), _mount(state, one["state"]), _mount(self.store(spec.project, source.repository).objects, one["objects"], read_only=True)]
            places.append(one)
        code = folder / "code"  # a file: with thousands of tags it is too long for an argument
        await asyncio.to_thread(code.write_text, json.dumps([source.model_dump(exclude={"repository", "folder"}) for source in spec.sources]))
        code.chmod(0o644)
        mounts.append(_mount(code, "/plainboard/code", read_only=True))
        script = Path(checkout.__file__).read_text()
        command = ["/bin/sh", "-c", SCRIPT, "checkout", script, json.dumps(places)]
        container, ended = await self.run_to_end(spec.project, self.container(spec.project, "checkout", self.own_image, command, mounts, memory_mb=max(spec.memory_mb, 1024)), folder, CHECKOUT_SECONDS, build.slots)
        await self.docker.remove(container)
        if ended is None or ended.code or ended.killed:
            said = _text(folder / "output")[-800:]
            raise NoRoom(f"No space left for the code: {said}") if "No space left" in said else Away(f"The code could not be checked out: {said or 'it did not end in time'}")

    async def _collect(self, build: Build) -> None:
        """The result files the build was asked for, as one archive next to its output."""
        spec, folder = build.spec, build.folder / "results"
        source = next(s for s in spec.sources if s.folder == spec.cwd)
        self._tell(build, "Collecting the result files")
        mounts = await asyncio.to_thread(self.log_files, folder)
        archive = folder / "archive"
        archive.write_bytes(b"")
        tree = self.space.path(f"{spec.project}/{source.repository}/{spec.slot}")
        mounts += [_mount(self._give(archive), "/plainboard/results"), _mount(tree, f"/build/{source.folder}", read_only=True)]
        code = folder / "code"
        await asyncio.to_thread(code.write_text, json.dumps({"patterns": spec.results, "most": spec.results_max_mb * MB}))
        code.chmod(0o644)
        mounts.append(_mount(code, "/plainboard/code", read_only=True))
        command = ["/bin/sh", "-c", SCRIPT, "results", Path(results.__file__).read_text(), json.dumps({"top": f"/build/{source.folder}", "target": "/plainboard/results"})]
        container, ended = await self.run_to_end(spec.project, self.container(spec.project, "results", self.own_image, command, mounts, memory_mb=1024), folder, RESULTS_SECONDS, [])
        await self.docker.remove(container)
        said = _text(folder / "output")
        if ended is not None and (ended.killed or ended.code):
            if "No space left" in said:
                raise NoRoom("No space left for the result files")
            raise Away(f"The result files could not be collected: {said[-800:]}")
        about = json.loads(said) if ended else {"missing": [], "error": "the result files could not be collected in time"}
        size = archive.stat().st_size if not about["error"] else 0
        build.state = build.state.model_copy(update={"results_bytes": size, "results_missing": about["missing"], "results_error": about["error"]})

    async def _follow(self, build: Build, container: str) -> None:
        spec, running = build.spec, Running({k: build.base.get(k, 0) for k in (*build.slots, f"{build.spec.project}/cache")}, build)
        build.container = container
        self._running[container] = running
        self.space.begin(container)
        away_since: float | None = None
        stats_at = 0.0
        try:
            if build.want:  # it was being stopped when the former process ended (or while it started)
                self._spawn(self._stop_container(container, STOP_GRACE_SECONDS))
            while True:
                try:
                    about = await self.docker.inspect(container)
                    away_since = None
                except DockerError as exc:
                    away_since = away_since or time.monotonic()
                    if time.monotonic() - away_since > DOCKER_AWAY_SECONDS:
                        raise Away(f"Docker does not answer: {exc}") from exc
                    await asyncio.sleep(POLL_SECONDS)
                    continue
                if about is None:
                    raise Away("Its container is gone")
                running.frozen |= bool(about["State"].get("Paused")) and not running.switch  # by the former process, perhaps
                started = _when(about["State"].get("StartedAt") or "")
                if build.state.phase != "running":
                    build.state = BuildState(phase="running", started_at=started or time.time())
                    await build.save()
                if about["State"]["Status"] in ("exited", "dead"):
                    await self._judge(build, about)
                    return
                if spec.seconds and not build.want and time.time() - (build.state.started_at or 0) > spec.seconds:
                    self.stop(spec.id, detail=f"Time limit of {spec.seconds} s reached")
                if time.monotonic() - stats_at > STATS_SECONDS:
                    stats_at = time.monotonic()
                    with suppress(DockerError, KeyError, TypeError):
                        self._note(build, await self.docker.stats(container))
                await asyncio.sleep(POLL_SECONDS)
        finally:
            self._running.pop(container, None)
            self.space.end(container)

    @staticmethod
    def _note(build: Build, stats: dict) -> None:
        memory, cpu = stats.get("memory_stats") or {}, stats.get("cpu_stats") or {}
        details = memory.get("stats") or {}
        # Without the file cache, which gives way: it would make every build look as large as its limit.
        used = int(memory.get("usage") or 0) - int(details.get("inactive_file") or details.get("total_inactive_file") or 0)
        seconds = int((cpu.get("cpu_usage") or {}).get("total_usage") or 0) / 1e9
        build.state = build.state.model_copy(update={"peak_memory_mb": max(build.state.peak_memory_mb, used // MB), "cpu_seconds": round(max(build.state.cpu_seconds, seconds), 1)})

    async def _judge(self, build: Build, about: dict) -> None:
        ended = self._ended(about, build.folder)
        finished = _when(about["State"].get("FinishedAt") or "")
        if build.want:
            await self._finish(build, *build.want, at=finished)
        elif ended.out_of_memory and ended.code:
            await self._finish(build, "memory", f"It needed more than its {build.spec.memory_mb} MB of memory", at=finished)
        elif ended.killed:
            await self._finish(build, "lost", "Its container was ended from outside (Docker or the server restarted)", at=finished)
        elif ended.code and (build.starved or self.space.free() < STARVED):
            await self._finish(build, "disk", "The server's disk was full", at=finished)
        elif ended.code and "access" in _text(build.folder / "exit"):
            await self._finish(build, "access", "Git asked for a sign-in, which a build server does not have", at=finished)
        else:
            if build.spec.results:
                await self._collect(build)
            await self._finish(build, *(build.want or ("exited", "")), code=None if build.want else ended.code, at=finished)

    async def _finish(self, build: Build, end: BuildEnd, detail: str, code: int | None = None, at: float | None = None) -> None:
        final = build.state.model_copy(update={"phase": "ended", "detail": detail, "end": end, "exit_code": code, "finished_at": at or time.time()})
        await build.save(final)  # first of all: whatever happens now, the end is known
        log.info("Build %s of project %s: %s%s", build.spec.id, build.spec.project, end, f" {code}" if code is not None else "")
        grew = 0
        try:
            with self.space.changing():  # up to space.end, nothing is awaited in between
                grew = await self._clear_up(build, end)
        except Exception:  # its end must reach the app in any case
            log.exception("Clearing up after build %s", build.spec.id)
        ended = final.model_copy(update={"disk_mb": grew // MB})
        await build.save(ended)
        build.state, build.container = ended, ""

    async def _clear_up(self, build: Build, end: BuildEnd) -> int:
        """Removes what only this build needed; the bytes its folders grew by."""
        layer = self.space.layers.get(build.container, 0)
        try:
            await self.docker.remove(build.container or self._name(build))
        except DockerError:
            self._spawn(self._remove_container(self._name(build)))
        await self._drop_network(build.spec.project)
        if (build.folder / "checkout").exists():
            await self.space.discard(build.folder / "checkout")
        if not build.base:  # it never got as far as its folders
            return 0
        keys, dropped = [*build.slots, f"{build.spec.project}/cache"], 0
        if end == "disk":  # what filled the disk goes at once, or the next build would be stopped for it
            dropped = sum(self.space.bytes_of(k) for k in build.slots)
            await asyncio.gather(*(self.space._drop(key) for key in build.slots if key in self.space.units))
            keys = keys[-1:]
        await self.space.flush()
        if await self.space.measure(keys, timeout=5):
            self._spawn(self.space.measure_later(keys))
        return max(0, dropped + sum(self.space.bytes_of(k) for k in keys) - sum(build.base.values())) + layer

    # Disk, while builds run

    async def _make_room(self, need: int) -> None:
        measured = False
        while self._running and self.space.room() < max(need, MIN_ROOM):
            if self._deciding or self.space.room() < self._tolerated or any(r.leaves for r in self._running.values()):
                await asyncio.sleep(POLL_SECONDS)  # one is being stopped, perhaps: its room comes back
            elif measured:
                break
            else:  # others write to this disk too
                await self._measure_running(MEASURE_SECONDS)
                measured = True
        await self.space.ensure(need)

    async def pull(self, image: str) -> str:
        """Under the disk limit, as a container is. What it is counted as until ``space.end``."""
        key = f"pull:{secrets.token_hex(6)}"
        task = asyncio.ensure_future(self.docker.pull(image))
        running = self._running[key] = Running({}, pull=task)
        self.space.begin(key)
        try:
            with self.space.adding():
                await task
                found = await self.docker.image(image) or {}
                size = next((int(i.get("Size") or 0) for i in await self.docker.images() if i.get("Id") == found.get("Id")), 0)
                self.space.set_layer(key, size)
            return key
        except BaseException as exc:
            task.cancel()
            self.space.end(key)
            if running.cut and isinstance(exc, asyncio.CancelledError):
                raise NoRoom(f"The server's disk limit was reached while the image {image} was pulled") from exc
            raise
        finally:
            self._running.pop(key, None)

    async def _watch(self) -> None:
        pause = POLL_SECONDS
        while True:
            await asyncio.sleep(pause)
            pause = POLL_SECONDS
            if not self._running:
                self.space.rebase()
                continue
            try:
                pause = min(pause, max(LOOK_SECONDS, self._look_at_disk() / FASTEST))
            except Exception:
                log.exception("Looking at the disk")

    def _look_at_disk(self) -> int:
        """Never waits, neither for a measurement nor for Docker: the free space alone tells when it gets tight. Then
        all containers stand still until it is clear who has to go, so nothing is written meanwhile."""
        space = self.space
        for running in self._running.values():
            if running.build:
                output.trim(running.build.output)
                running.build.starved |= space.free() < STARVED
        room = space.room()
        if not self._deciding:
            self._foresee(room)
        if space.lazy and room < LAZY_ROOM and not self._flushing:
            self._flushing = self._spawn(self._flush())
        if room >= self._margin:
            self._tolerated = 0
        if self._deciding or room - self._margin < self._tolerated or (room < 0 and space.free() < STARVED):
            self._halt(True)
            if not self._deciding:
                self._deciding = self._spawn(self._decide())
            return 0
        self._halt(False)
        if not self._measuring:
            soon = space.written() > room or (space.stale and space.settled)
            if time.monotonic() - self._measured > max(SOON_SECONDS if soon else REMEASURE_SECONDS, 20 * self._measure_took):
                self._measuring = self._spawn(self._measure_quietly())
        return room

    def _foresee(self, room: int) -> None:
        now, free = time.monotonic(), self.space.free()
        if self._seen and now > self._seen[0]:
            self._speed = max((self._seen[1] - free) / (now - self._seen[0]), self._speed * 0.8)  # some write in bursts
        self._seen = now, free
        self._share = min(1.0, self._share + 0.02)
        self._margin = int(min(self._speed * self._share * (min(self._pause_took, MOST_PAUSE) + LOOK_SECONDS), MOST_MARGIN, max(0, self.space.total_used() + room) / 16))

    async def _flush(self) -> None:
        begun = time.monotonic()
        try:
            await self.space.flush()
            await asyncio.sleep(min(POLL_SECONDS, time.monotonic() - begun))  # not all the time
        finally:
            self._flushing = None

    def _halt(self, halt: bool) -> None:
        for container, running in self._running.items():
            if running.pull or (halt and running.leaves):
                continue
            running.halt = halt
            if running.frozen != halt and not running.switch:
                running.switch = self._spawn(self._switch(container, running))

    async def _switch(self, container: str, running: Running) -> None:
        try:
            while running.frozen != running.halt:
                halt, begun = running.halt, time.monotonic()
                await (self.docker.pause(container) if halt else self.docker.unpause(container))
                running.frozen, running.stubborn = halt, False
                if halt:
                    self._pause_took += (time.monotonic() - begun - self._pause_took) / 2
                    self._seen = None  # what it wrote before says nothing about later
        except DockerError as exc:  # then it is only stopped a little later
            running.stubborn = True
            log.warning("Could not pause %s or let it go on: %s", container[:12], exc)
            await asyncio.sleep(POLL_SECONDS)
        finally:
            running.switch = None

    async def _decide(self) -> None:
        """The limit is reached, as far as the free space tells: measures, deletes what is unused, stops the one that grew most."""
        space, margin = self.space, self._margin
        try:
            leaving = {c: r for c, r in self._running.items() if r.leaves}
            for container, running in leaving.items():
                if not running.pull:
                    self._spawn(self._stop_container(container, 0))
            with suppress(TimeoutError):  # what goes already gives its room back first
                async with asyncio.timeout(LEAVE_SECONDS):
                    while not space.settled or any(c in self._running for c in leaving) or any(r.halt and r.switch and not r.stubborn for r in self._running.values()):
                        await asyncio.sleep(min(POLL_SECONDS, LOOK_SECONDS))
            urgent = space.free() < space.limits.disk_free_gb * GB / 2
            missing: set[str] = set()
            if not urgent:  # the guess may be wrong: others write to this disk too
                known, written = space.known(), space.written()
                missing = await self._measure_halted()
                if not missing and written:  # only as far as the builds are what writes so fast
                    self._share = min(1.0, max(0.0, (space.known() - known) / written))
                    margin = int(margin * self._share)
            if space.room() >= margin:
                return
            freed = await space.clean(margin - space.room())
            if space.room() < margin and (urgent or freed):
                missing = await self._measure_halted()
            if space.room() >= margin:
                return
            grown = await self._grown(missing)
            if not grown:
                return
            container = max(grown, key=lambda c: grown[c])
            if grown[container] < MIN_GROWTH and space.free() > STARVED:
                self._tolerated = min(0, space.room()) - MIN_GROWTH  # none of them is to blame: they go on until one is
                return
            log.warning("The disk limit is reached: stopping %s, which wrote %.1f GB", container[:12], grown[container] / GB)
            running = self._running[container]
            if running.build:
                self.stop(running.build.spec.id, "disk", "The server's disk limit was reached while it ran", grace=0)
                return
            running.cut = True
            if running.pull:
                running.pull.cancel()
            else:
                self._spawn(self._stop_container(container, 0))
        except DockerError as exc:
            log.warning("Looking at the disk: %s", exc)
            await asyncio.sleep(POLL_SECONDS)
        except Exception:
            log.exception("Looking at the disk")
            await asyncio.sleep(POLL_SECONDS)
        finally:
            self._deciding = None

    async def _measure_halted(self) -> set[str]:
        halted = {c for c, r in self._running.items() if r.frozen}
        missing = await self._measure_running(MEASURE_SECONDS)
        if not missing and halted == {c for c, r in self._running.items() if not r.leaves}:
            self.space.rebase()  # all stood still: what was written meanwhile is not theirs
        return missing

    async def _grown(self, missing: set[str]) -> dict[str, int]:
        """What each container wrote. The growth of a cache several use is charged to the one that wrote most, by Docker's numbers."""
        space, loose = self.space, self.space.written()  # loose: not found in any folder
        running = {c: r for c, r in self._running.items() if not r.leaves}
        users: dict[str, list[str]] = defaultdict(list)
        for container, one in running.items():
            for key in one.base:
                users[key].append(container)
        shared = {c for several in users.values() if len(several) > 1 for c in several}
        wrote = dict(zip(shared, await asyncio.gather(*map(self._wrote, shared)), strict=True))
        grown = {c: loose if r.pull else space.layers.get(c, 0) + (loose if c in missing else 0) for c, r in running.items()}
        for key, several in users.items():
            writer = max(several, key=lambda c: wrote.get(c, (0, 0)))
            grown[writer] += space.bytes_of(key) - running[writer].base[key] + (loose if key in missing else 0)
            for container in several:  # the others are not blamed for it when that one is gone
                if container != writer:
                    running[container].base[key] = space.bytes_of(key)
        return grown

    async def _wrote(self, container: str) -> tuple[int, int]:
        """To the disk or still in memory; then the CPU time, for file systems that do not count for containers (ZFS)."""
        try:
            stats = await self.docker.stats(container)
        except DockerError:
            return 0, 0
        done = sum(int(n.get("value") or 0) for n in (stats.get("blkio_stats") or {}).get("io_service_bytes_recursive") or [] if str(n.get("op")).lower() == "write")
        memory = (stats.get("memory_stats") or {}).get("stats") or {}
        cpu = ((stats.get("cpu_stats") or {}).get("cpu_usage") or {}).get("total_usage")
        return done + int(memory.get("file_dirty") or 0) + int(memory.get("file_writeback") or 0), int(cpu or 0)

    async def _measure_quietly(self) -> None:
        try:
            await self._measure_running(3600, urgent=False)
        except DockerError as exc:
            log.warning("Measuring the builds' folders: %s", exc)
        except Exception:
            log.exception("Measuring the builds' folders")
        finally:
            self._measuring = None

    async def _measure_running(self, timeout: float, urgent: bool = True) -> set[str]:
        """What was not measured in time: folders and containers."""
        begun, space = time.monotonic(), self.space
        await space.flush()
        containers = [c for c, r in self._running.items() if not r.pull]
        missing = set(containers)

        async def layer(container: str) -> None:
            with suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    about = await self.docker.inspect(container, size=True)
                    if container in space.layers and about:
                        space.set_layer(container, int(about.get("SizeRw") or 0))
                    missing.discard(container)

        mark = space.mark()
        try:
            late, *_ = await asyncio.gather(space.measure(sorted({k for r in self._running.values() for k in r.base}), timeout, urgent), *map(layer, containers))
            missing |= late
            if mark and not missing:
                space.rebase(mark)
        finally:
            space.unmark(mark)
            self._measured = time.monotonic()
            self._measure_took = self._measured - begun
        return missing


def _mount(source: Path, target: str, read_only: bool = False) -> dict:
    return {"Type": "bind", "Source": str(source), "Target": target, "ReadOnly": read_only}


def _text(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            return fh.read(1024 * 1024).decode(errors="replace").strip()
    except OSError:
        return ""
