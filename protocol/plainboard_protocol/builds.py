"""Builds on build servers: what the app says to the project's runner (pack the code, mirror a job)
and to the builder on a build server, which connected out like an external runner (tunnel.py).

A build is one command on one exact code state. The code travels as git packs: the builder says which
commits it has, the runner packs the rest. ``BuildEnd`` keeps apart what the code did and what the
machine did: only ``exited`` says something about the code."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

BUILD_ID = r"^[0-9a-f]{8,32}$"
SHA = r"^[0-9a-f]{40,64}$"
NAME = r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,99}$"  # one folder name, never a path
REF = r"^refs/(heads|tags|remotes)/[^\x00-\x20\x7f~^:?*\[\\]{1,400}$"
MAX_REFS = 20_000  # of a repository together with its submodules
MAX_OBJECTS = MAX_REFS + 2000  # named in one request: what the refs point at, the commits, the newest builds



def _within(path: str) -> str:
    if path.startswith("/") or "\0" in path or ".." in path.split("/"):
        raise ValueError("Not a path within the repository")
    return path


Within = Annotated[str, Field(max_length=1000), AfterValidator(_within)]

MIRROR_FEATURE = "builds"  # in a runner's hello (FEATURES): it can pack code and mirror a build as a job
COMMAND = "pb-build"  # what agents start their builds with, in the runner and inside a build
COMMAND_FEATURE = "build_command"  # in a runner's hello: it has that command
AGENT_FEATURE = "agent_builds"  # in a builder's hello: it knows BuildSpec.subdir and results
BUILDER_ROLE = "builder"  # in the hello of a build server ("role"); a runner says none

BuildEnd = Literal[
    "exited",  # the command ended by itself: exit_code counts
    "stopped",  # PlainBoard stopped it: cancelled, or the time limit
    "lost",  # the server went away, or no longer knows it
    "disk",  # stopped because the server's disk limit was reached
    "memory",  # killed for want of memory
    "environment",  # the image or the project's setup script failed on this server
    "access",  # it failed after git asked for a sign-in, which a build server never has
]


def _inside(path: str) -> str:
    if any(part in ("", ".", "..") or part.lower() == ".git" for part in path.split("/")) or any(ord(c) < 32 for c in path):
        raise ValueError("Not a path inside the repository")
    return path


Sha = Annotated[str, Field(pattern=SHA)]
SubmodulePath = Annotated[str, Field(max_length=1000), AfterValidator(_inside)]


class BuildCode(BaseModel):
    """What the clone on the project's runner looks like at a commit, beside its files: the build finds the same."""

    commit: Sha
    branch: str = Field(default="", max_length=400)  # HEAD is on it; empty: detached
    refs: dict[Annotated[str, Field(pattern=REF)], Annotated[str, Field(pattern=rf"{SHA}|^ref: {REF[1:]}")]] = Field(default_factory=dict, max_length=MAX_REFS)
    origin: str = Field(default="", max_length=2000)  # address of the remote, without any sign-in

    def wanted(self) -> list[str]:
        """The objects the build's git has to find."""
        return list(dict.fromkeys([self.commit, *(x for x in self.refs.values() if not x.startswith("ref: "))]))


class BuildSubmodule(BuildCode):
    path: SubmodulePath  # from the top of the repository, also of a nested one; the outer one comes first


class BuildSource(BuildCode):
    """The code state of one repository. ``folder`` is its name in the build's working folder. A submodule is
    checked out at the commit named here, whatever the repository records; one not named is an empty folder."""

    repository: int
    folder: str = Field(pattern=NAME)
    submodules: list[BuildSubmodule] = Field(default_factory=list, max_length=1000)


class BuildHeadsSpec(BaseModel):
    """To the builder: which of these commits (or tags) does it have already?"""

    project: int
    repository: int
    commits: list[Sha] = Field(default_factory=list, max_length=MAX_OBJECTS)
    submodule: str = ""  # the newest of this submodule (its path) instead of the repository's


class BuildHeads(BaseModel):
    have: list[str] = Field(default_factory=list)  # the asked ones it has, and the newest it built


class BuildPlace(BaseModel):
    """A clone on the project's runner. Exactly one: ``workspace`` with ``folder`` (an agent's clone) or ``train``
    (the runner's own clone)."""

    commit: Sha
    workspace: str | None = None
    folder: str | None = Field(default=None, pattern=NAME)
    train: str | None = Field(default=None, max_length=100)


class BuildDescription(BuildCode):
    """The project's runner's answer to a ``BuildPlace``: what goes into the ``BuildSource``."""

    submodules: list[BuildSubmodule] = Field(default_factory=list)
    problem: str = ""  # something of it can't be had on a build server: the build has to run here


class BuildPackSpec(BuildPlace):
    """To the project's runner: the commit (and ``more``: what refs point at) as a git pack without what the
    builder has."""

    have: list[Sha] = Field(default_factory=list, max_length=MAX_OBJECTS)
    more: list[Sha] = Field(default_factory=list, max_length=MAX_OBJECTS)
    submodule: SubmodulePath | None = None  # the commit is of the submodule checked out there


class BuildEnvironment(BaseModel):
    """What a project's builds run in. The builder prepares it once and again when it changes."""

    image: str = Field(default="", max_length=300)  # empty: PlainBoard's own
    setup_script: str = ""


class BuildSpec(BaseModel):
    """To the builder: run it. Its sources were sent before."""

    id: str = Field(pattern=BUILD_ID)
    project: int
    slot: str = Field(pattern=NAME)  # whose folder: "checks", "agent-12"
    sources: list[BuildSource] = Field(min_length=1, max_length=20)
    cwd: str = Field(pattern=NAME)  # the folder of one of the sources
    subdir: Within = ""  # the command starts in this folder of ``cwd``
    command: str
    # Files and folders wanted back once the command ended, as patterns from the top of ``cwd``.
    results: list[Within] = Field(default_factory=list, max_length=100)
    results_max_mb: int = Field(default=4096, ge=1)
    environment: BuildEnvironment = Field(default_factory=BuildEnvironment)
    env: dict[str, str] = Field(default_factory=dict)  # only secrets the project released for builds
    memory_mb: int = Field(ge=256)
    cpu_weight: int = Field(default=100, ge=1, le=10000)
    cpus: float | None = Field(default=None, gt=0)  # a hard limit; None: shared by weight
    disk_mb: int = Field(default=0, ge=0)  # expected growth; made free before it starts
    seconds: int | None = Field(default=None, gt=0)  # time limit from the command's start


class BuildState(BaseModel):
    phase: Literal["preparing", "running", "ended"]
    detail: str = ""  # e.g. what is being prepared, or why it ended
    end: BuildEnd | None = None
    exit_code: int | None = None
    output_bytes: int = 0  # length of the output so far
    started_at: float | None = None  # the command, not its preparation (unix time)
    finished_at: float | None = None
    peak_memory_mb: int = 0
    cpu_seconds: float = 0
    disk_mb: int = 0  # how much its folder grew
    results_bytes: int = 0  # the archive of its result files (GET /builds/{id}/results)
    results_missing: list[str] = Field(default_factory=list)  # patterns nothing was found for
    results_error: str = ""  # why there is no archive, e.g. larger than allowed


class BuildsKnown(BaseModel):
    """Every build the builder knows, running or ended and not yet forgotten."""

    builds: dict[str, BuildState] = Field(default_factory=dict)


class BuilderLimits(BaseModel):
    """What the build server may use. None: all of the machine (less a small reserve)."""

    cpus: float | None = Field(default=None, gt=0)
    memory_mb: int | None = Field(default=None, ge=512)
    disk_max_gb: float | None = Field(default=None, gt=0)
    disk_free_gb: float = Field(default=20, ge=0)


class BuilderStatus(BaseModel):
    ready: bool  # the self-test passed
    problem: str = ""  # why not
    arch: str = ""  # x86_64, aarch64
    cpus: int = 0
    memory_mb: int = 0
    disk_total_gb: float = 0
    disk_free_gb: float = 0
    disk_used_gb: float = 0  # everything the builder caused
    warm: dict[int, list[str]] = Field(default_factory=dict)  # project -> slots with a kept folder


class MirrorJobSpec(BaseModel):
    """To the project's runner: a job without a process, which shows a build that runs elsewhere."""

    id: str = Field(pattern=BUILD_ID)


class MirrorJobLength(BaseModel):
    length: int  # bytes of output it has now


class MirrorJobEnd(BaseModel):
    exit_code: int
    hide: list[str] = Field(default_factory=list)  # secret values that must not show in the preview


class AgentBuildSource(BaseModel):
    """One of the agent's clones and the commit that holds its exact state, uncommitted work included."""

    folder: str = Field(pattern=NAME)
    commit: str = Field(pattern=SHA)


class AgentBuildIn(BaseModel):
    """From the command in an agent's shell (runner build_command.py) to the app. ``id`` is the command's own: sent
    twice it is one build."""

    id: str = Field(pattern=BUILD_ID)
    sources: list[AgentBuildSource] = Field(min_length=1, max_length=20)  # the first is where the command runs
    subdir: Within = ""
    command: str = Field(min_length=1, max_length=100_000)
    results: list[Within] = Field(default_factory=list, max_length=100)
    env: dict[str, str] = Field(default_factory=dict, max_length=100)
    here: str = Field(default="", max_length=300)  # why only the runner can build it, e.g. no commit can be made of it
    no_local: bool = False  # never on the runner: without a build server it ends (``AgentBuildOut.no_server``)


class AgentBuildOut(BaseModel):
    """What the command does now. ``wait``: go on asking; ``local``: run it right there and say how it ended;
    ``results``: fetch the result files, then say so; ``done``."""

    do: Literal["wait", "local", "results", "done"]
    running: bool = False
    log_path: str = ""  # its output, on the runner
    log: int = 0  # counts up each time the output begins anew: what came before does not count
    end: BuildEnd | None = None
    exit_code: int | None = None
    results_missing: list[str] = Field(default_factory=list)
    results_error: str = ""
    reason: str = ""  # why it waits, or ended without a result
    detail: str = ""  # more about that which changes all the time: how many builds run, its place
    no_server: bool = False  # ``done`` because of ``no_local``


class AgentBuildEnd(BaseModel):
    """From the command. ``exit_code``: how it ended on the runner (``local``); None: the result files are here."""

    exit_code: int | None = None
    log: int = 0  # the attempt whose result files were fetched
