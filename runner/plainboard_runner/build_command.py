"""``pb-build``: an agent's builds, tests and linters, the same command whether or not there is a build server.

``WRAPPER`` is what is on the PATH, a shell script: in the runner it starts this file (``install``), inside a
build and wherever builds don't run on servers it only runs the command. The app says what happens (the models
``AgentBuild*`` in protocol/builds.py): the build runs on a server and its log appears in a file on this runner,
or it is this command's turn to run it right here, in the agent's clone.

What is built is the exact state of the clone as a commit nobody sees: made in an index of its own, on no
branch. Only the standard library, and nothing of PlainBoard's: it starts often and must start fast."""

from __future__ import annotations

import gzip
import json
import os
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn

NAME = "pb-build"
TOKEN, URL, WORKSPACE, INSIDE = "PLAINBOARD_BUILDS", "PLAINBOARD_BUILDS_URL", "PLAINBOARD_WORKSPACE", "PLAINBOARD_BUILD"

RUNNING_SECONDS, WAITING_SECONDS, LOCAL_SECONDS = 1.0, 2.0, 5.0  # between questions to the app
SAY_WAITING_SECONDS = 15.0
SAY_CHANGED_SECONDS = 60.0  # at the earliest after the last line about it: the reason why it waits is another one
SAY_AGAIN_SECONDS = 600.0  # ... or the same, and only its place or the like changed
NO_SERVER = 69  # with --no-local, as sysexits.h's "service unavailable"; the wrapper has it too
GONE_SECONDS = 600.0  # the app does not answer for so long: the command runs here
ASK_SECONDS = 30.0
STOP_SECONDS = 10.0  # for a command that runs here to end, before it is killed
READ = 1024 * 1024
PIECE_MOST = 16 * READ  # one read of tarfile: a header, or a piece of a file
UNFOLDED_MOST = 4400 * READ  # of the result files with their headers: more than BuildSpec.results_max_mb

WRAPPER = r"""#!/bin/sh
# Of PlainBoard, written anew at each start.
if [ -z "$PLAINBOARD_BUILD" ] && [ -n "$PLAINBOARD_BUILDS" ] && [ -f '@SCRIPT@' ]; then
  exec '@PYTHON@' -I '@SCRIPT@' "$@"
fi
usage() {
  cat <<'END'
Usage: pb-build [options] -- <command> [arguments]
       pb-build [options] -c '<shell command line>'

Runs a build, test or linter on a build server of the project, or right here if there is none. It builds the
current repository as it is now, with uncommitted and new files (not ignored ones), prints the output and ends
with the command's exit code.

  -r, --result PATTERN    bring this file or folder back, also an ignored one (e.g. -r target/release/app,
                          -r 'dist/**'); from the current folder, may be given several times. A link to a folder
                          in the path (target) is followed where it is written out, not where a * finds it
  -w, --with REPOSITORY   the build also needs this other clone of your workspace, next to this one as here
  -e, --env NAME[=VALUE]  set this variable for the command; your shell's variables don't go along by themselves
  -c, --shell LINE        a shell command line instead of a command
      --no-local          never run it right here. When no build server can take it, or the last one goes away
                          meanwhile, it ends with exit code 69 and a line that says why; a busy one is waited for.
                          Inside a build it changes nothing
END
}
line=
only=
while [ $# -gt 0 ]; do
  case "$1" in
    --) shift; break ;;
    -h|--help) usage; exit 0 ;;
    -c|--shell|-r|--result|-w|--with|-e|--env)
      if [ $# -lt 2 ]; then echo "pb-build: $1 needs a value" >&2; exit 2; fi
      case "$1" in
        -c|--shell) line=$2 ;;
        -e|--env) case "$2" in *=*) export "$2" ;; esac ;;
      esac
      shift 2 ;;
    --no-local) only=1; shift ;;
    --shell=*) line=${1#--shell=}; shift ;;
    --env=*=*) export "${1#--env=}"; shift ;;
    --result=*|--with=*|--env=*) shift ;;
    -*) echo "pb-build: unknown option $1 (pb-build --help)" >&2; exit 2 ;;
    *) break ;;
  esac
done
if [ -z "$line" ] && [ $# -eq 0 ]; then usage >&2; exit 2; fi
if [ -n "$only" ] && [ -z "$PLAINBOARD_BUILD" ]; then
  echo "pb-build: not run (--no-local): there are no build servers for this shell." >&2
  exit 69
fi
if [ -z "$line" ] && [ $# -eq 1 ]; then case "$1" in *[[:space:]]*) line=$1 ;; esac; fi
if [ -n "$line" ]; then
  if command -v bash >/dev/null 2>&1; then exec bash -c "$line"; fi
  exec sh -c "$line"
fi
exec "$@"
"""


def wrapper(python: str = "", script: str = "") -> str:
    """Without a script it only ever runs the command: what a build itself finds under the name."""
    return WRAPPER.replace("@PYTHON@", python).replace("@SCRIPT@", script)


def install() -> None:
    """Put the command on the agents' PATH. Not from a checkout somebody tests: it would take over this machine's."""
    here = Path(__file__).absolute()
    folder = os.environ.get("PLAINBOARD_COMMANDS") or (str(Path.home() / ".local/bin") if here.is_relative_to("/opt/plainboard") else "")
    if not folder:
        return
    target = Path(folder) / NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    fresh = target.with_name(f".{NAME}.{os.getpid()}")
    fresh.write_text(wrapper(sys.executable, str(here)))
    fresh.chmod(0o755)
    os.replace(fresh, target)


def environment(env: dict[str, str], url: str) -> dict[str, str]:
    """An external runner reaches the app at another address (``url``) than the built-in one."""
    return {**env, URL: url} if url and env.get(TOKEN) else env


# --- what is to be done -----------------------------------------------------------------------


class Usage(Exception):
    pass


class OnlyHere(Exception):
    """This state can't be built elsewhere. The text says why, for people."""


class Interrupted(BaseException):
    def __init__(self, number: int) -> None:
        self.number = number


class Over(Exception):
    """The turn or job this belongs to is over."""


class Gone(Exception):
    """The app does not answer, or does not know builds."""


class Options:
    def __init__(self, args: list[str]) -> None:
        self.results: list[str] = []
        self.neighbours: list[str] = []
        self.env: dict[str, str] = {}
        self.no_local = False
        line = ""
        names = {"-c": "shell", "--shell": "shell", "-r": "result", "--result": "result", "-w": "with", "--with": "with", "-e": "env", "--env": "env"}
        while args:
            word = args[0]
            if word == "--":
                args = args[1:]
                break
            if not word.startswith("-"):
                break
            if word == "--no-local":
                self.no_local, args = True, args[1:]
                continue
            flag, given, value = word.partition("=") if word.startswith("--") else (word, "", "")
            if flag not in names:
                raise Usage(f"unknown option {word} ({NAME} --help)")
            if not given:
                if len(args) < 2:
                    raise Usage(f"{word} needs a value")
                value, args = args[1], args[1:]
            args = args[1:]
            what = names[flag]
            if what == "shell":
                line = value
            elif what == "result":
                self.results.append(value)
            elif what == "with":
                self.neighbours.append(value.strip("/"))
            else:
                name, sets, text = value.partition("=")
                if sets or name in os.environ:
                    self.env[name] = text if sets else os.environ[name]
        if not line and len(args) == 1 and any(c.isspace() for c in args[0]):
            line = args[0]
        if not line and not args:
            raise Usage(f"what is to be run? ({NAME} --help)")
        self.line = line or shlex.join(args)
        self.argv = [shutil.which("bash") or "sh", "-c", line] if line else args


def say(text: str) -> None:
    print(f"{NAME}: {text}", file=sys.stderr, flush=True)


def not_run(why: str, shown: bool = False) -> int:
    say(f"not run (--no-local): {why}" + (" The output above does not count." if shown else ""))
    return NO_SERVER


# --- the state of a clone -----------------------------------------------------------------------

IDENTITY = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "PlainBoard"), ("EMAIL", "builds@plainboard.local"), ("DATE", "@0 +0000"))}


def git(where: Path, *args: str, env: dict[str, str] | None = None, data: bytes | None = None) -> bytes:
    done = subprocess.run(["git", *args], cwd=where, input=data, capture_output=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", **(env or {})})
    if done.returncode:
        raise OnlyHere(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()[-200:]}")
    return done.stdout


def snapshot(top: Path) -> str:
    """The clone as it is now as a commit: tracked files as they are on disk, and new ones git does not ignore. Its
    working tree, index, branches and stash stay as they are. The same state is the same commit."""
    git_dir = Path(os.fsdecode(git(top, "rev-parse", "--absolute-git-dir")).strip())
    head = subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD^{commit}"], cwd=top, capture_output=True, text=True).stdout.strip()
    fd, index = tempfile.mkstemp(prefix="plainboard-build-", suffix=".index", dir=git_dir)
    os.close(fd)
    env = {"GIT_INDEX_FILE": index}
    try:
        if (git_dir / "index").exists():
            shutil.copyfile(git_dir / "index", index)
        else:
            os.unlink(index)
        quiet = ("-c", "core.safecrlf=false", "-c", "advice.addEmbeddedRepo=false")
        git(top, *quiet, "add", "-u", env=env)
        new = [name for name in git(top, "ls-files", "-z", "--others", "--exclude-standard", env=env).split(b"\0") if name]
        if repositories := [os.fsdecode(name) for name in new if name.endswith(b"/")]:
            say(f"left out, a repository of its own: {', '.join(repositories[:5])}")
        if new := [name for name in new if not name.endswith(b"/")]:
            git(top, "--literal-pathspecs", *quiet, "add", "--pathspec-from-file=-", "--pathspec-file-nul", env=env, data=b"\0".join(new))
        _submodules(top, env)
        tree = git(top, "write-tree", env=env).decode().strip()
    finally:
        Path(index).unlink(missing_ok=True)
        Path(index + ".lock").unlink(missing_ok=True)
    if head and tree == git(top, "rev-parse", f"{head}^{{tree}}").decode().strip():
        return head
    return git(top, "commit-tree", tree, *(["-p", head] if head else []), "-m", "Work in progress", env=IDENTITY).decode().strip()


def _submodules(top: Path, env: dict[str, str]) -> None:
    """A submodule that is checked out goes along as it is now, too: its state is what the outer commit records."""
    for entry in git(top, "ls-files", "-s", "-z", env=env).split(b"\0"):
        about, _, name = entry.partition(b"\t")
        if about.startswith(b"160000 ") and (top / os.fsdecode(name) / ".git").exists():
            commit = snapshot(top / os.fsdecode(name))
            git(top, "update-index", "-z", "--index-info", env=env, data=b"160000 " + commit.encode() + b"\t" + name + b"\0")


def place(workspace: Path) -> tuple[Path, str, str] | None:
    """The working tree this was called in, the folder of its clone in the workspace, and the folder in it. None: it is
    no clone PlainBoard knows."""
    done = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"], capture_output=True)
    found = os.fsdecode(done.stdout).splitlines()
    if done.returncode or len(found) != 2:
        return None
    top, common = Path(found[0]).resolve(), Path(found[1]).resolve()  # a worktree's commits are its clone's
    if common.name != ".git" or common.parent.parent != workspace.resolve():
        return None
    return top, common.parent.name, Path.cwd().resolve().relative_to(top).as_posix()


def from_top(pattern: str, top: Path, subdir: str) -> str:
    """A pattern as one from the top of the repository. Outside of it nothing is ever written."""
    parts: list[str] = []
    given = PurePosixPath(pattern)
    if given.is_absolute():
        if not given.is_relative_to(top.as_posix()):
            raise Usage(f"{pattern} is not in this repository")
        given, subdir = given.relative_to(top.as_posix()), "."
    for part in (PurePosixPath(subdir) / given).parts:
        if part == "..":
            if not parts:
                raise Usage(f"{pattern} is not in this repository")
            parts.pop()
        else:
            parts.append(part)
    if any(p.lower() == ".git" for p in parts):
        raise Usage(f"{pattern}: nothing in .git comes back")
    return "/".join(parts) or "**"


def _spelled(pattern: str) -> list[str]:
    """The folders at its start a pattern spells out (as builder/results.py)."""
    parts = pattern.split("/")
    return parts[: next((n for n, part in enumerate(parts) if set(part) & set("*?[")), len(parts) - 1)]


def through(pattern: str, top: Path) -> str:
    """A folder that is a link in the clone means the files in it, not the link."""
    where = top / pattern
    return f"{pattern}/**" if not set(pattern) & set("*?[") and where.is_symlink() and os.path.isdir(where) else pattern


# --- the result files ---------------------------------------------------------------------------


class Refused(Exception):
    pass


def _links(top: Path, patterns: list[str]) -> dict[tuple[str, ...], int]:
    """The clone's own links to folders that the patterns spell out, with the folders they lead to, open."""
    found: dict[tuple[str, ...], int] = {}
    for spelled in map(_spelled, patterns):
        for n in range(1, len(spelled) + 1):
            link, path = tuple(spelled[:n]), top.joinpath(*spelled[:n])
            if link not in found and path.is_symlink() and os.path.isdir(path):
                real = path.resolve()
                if not any(p.lower() == ".git" for p in real.parts):
                    found[link] = os.open(real, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    return found


def _asked(parts: list[str], pattern: list[str]) -> bool:
    """Whether a pattern names this path or a folder it is in."""
    if not pattern:
        return True
    if pattern[0] == "**":
        return any(_asked(parts[n:], pattern[1:]) for n in range(len(parts) + 1))
    return bool(parts) and (parts[0] == pattern[0] or fnmatchcase(parts[0], pattern[0])) and _asked(parts[1:], pattern[1:])


def _step(folder: int, name: str) -> int:
    """The folder ``name`` in an open one, made if it is missing. A link is not followed: it may lead anywhere."""
    try:
        os.mkdir(name, dir_fd=folder)
    except FileExistsError:
        if stat.S_ISLNK(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode):
            raise Refused(f"{name} is a symbolic link here, followed only if it leads to a folder and --result spells it out") from None
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)


def _parts(name: str) -> list[str]:
    parts = name.split("/")
    if any(p in ("", ".", "..") or p.lower() == ".git" for p in parts):
        raise Refused("not a path in the repository")
    return parts


def _link_stays(parts: list[str], target: str) -> bool:
    """Up only at its start: the folder above a name is another one if that name is a link."""
    if target.startswith("/"):
        return False
    at = parts[:-1]
    steps = [part for part in target.split("/") if part not in ("", ".")]
    up = next((n for n, part in enumerate(steps) if part != ".."), len(steps))
    if up > len(at) or ".." in steps[up:]:
        return False
    return not any(p.lower() == ".git" for p in [*at[: len(at) - up], *steps[up:]])


class _Unfolded:
    """The archive as tarfile reads it. A few bytes can unfold to any size, on a disk and in a memory others use too."""

    def __init__(self, source: gzip.GzipFile) -> None:
        self._source = source

    def read(self, size: int = -1) -> bytes:
        if not 0 <= size <= PIECE_MOST or self._source.tell() + size > UNFOLDED_MOST:
            raise tarfile.ReadError("they are larger than a build may bring back")
        return self._source.read(size)

    def seek(self, position: int) -> int:
        if position > UNFOLDED_MOST:
            raise tarfile.ReadError("they are larger than a build may bring back")
        return self._source.seek(position)

    def tell(self) -> int:
        return self._source.tell()


def unpack(archive: Path, top: Path, patterns: list[str]) -> list[str]:
    """The files into the working tree; what was refused. The archive comes from the build, so it is not trusted:
    every path is walked from the top without following a link, and a file takes its place only when it is whole.
    Only links the clone had before and the patterns spell out are followed, for nothing but what the patterns name."""
    refused = []
    links = _links(top, patterns)
    root = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with gzip.open(archive) as source, tarfile.open(fileobj=_Unfolded(source), mode="r:") as tar:  # type: ignore[arg-type]
            for member in tar:
                folder = os.dup(root)
                fresh = f".{NAME}-{secrets.token_hex(6)}"
                try:
                    parts = _parts(member.name)
                    if tuple(parts) in links:
                        raise Refused("it would replace a symbolic link to a folder")
                    if link := max((x for x in links if x == tuple(parts[: len(x)])), key=len, default=()):
                        if not any(_asked(parts, pattern.split("/")) for pattern in patterns):
                            raise Refused("not asked for, and behind a symbolic link")
                        os.close(folder)
                        folder = os.dup(links[link])
                        parts = parts[len(link) :]
                    if not (member.isreg() or member.issym()):
                        raise Refused("neither a file nor a link")
                    if member.issym() and not _link_stays(parts, member.linkname):
                        raise Refused("a link out of the repository")
                    for name in parts[:-1]:
                        inner = _step(folder, name)
                        os.close(folder)
                        folder = inner
                    if member.issym():
                        os.symlink(member.linkname, fresh, dir_fd=folder)
                    else:
                        source = tar.extractfile(member)
                        assert source is not None
                        with open(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder), "wb") as out:
                            shutil.copyfileobj(source, out, READ)
                            out.flush()
                            os.fchmod(out.fileno(), 0o755 if member.mode & 0o100 else 0o644)
                            os.utime(out.fileno(), (member.mtime, member.mtime))
                    os.rename(fresh, parts[-1], src_dir_fd=folder, dst_dir_fd=folder)
                except (Refused, OSError, tarfile.TarError) as exc:
                    try:
                        os.unlink(fresh, dir_fd=folder)
                    except OSError:
                        pass
                    if isinstance(exc, tarfile.TarError):
                        raise
                    refused.append(f"{member.name} ({exc.strerror if isinstance(exc, OSError) else exc})")
                finally:
                    os.close(folder)
    finally:
        for opened in (root, *links.values()):
            os.close(opened)
    return refused


# --- the app --------------------------------------------------------------------------------------


class App:
    def __init__(self) -> None:
        self.base = os.environ.get(URL, "").rstrip("/") + "/api/internal/builds"

    def open(self, method: str, path: str = "", body: dict | None = None, timeout: float = ASK_SECONDS, headers: dict[str, str] | None = None):
        request = urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode())
        for name, value in {"Authorization": f"Bearer {os.environ[TOKEN]}", "User-Agent": "PlainBoard-Runner", "Content-Type": "application/json", **(headers or {})}.items():
            request.add_header(name, value)
        return urllib.request.urlopen(request, timeout=timeout)

    def ask(self, method: str, path: str = "", body: dict | None = None) -> dict[str, Any]:
        """The app may restart and the line may break: asked again until it answers. Each question can be repeated."""
        since, pause = time.monotonic(), 0.5
        while True:
            try:
                with self.open(method, path, body) as answer:
                    data = answer.read()
                    return json.loads(data) if data else {}
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    raise Over from exc
                if exc.code in (403, 404, 405, 409, 413, 422):
                    raise Gone(f"{exc.code} {exc.read(500).decode(errors='replace')}") from exc
            except (OSError, ValueError):  # no connection, a time-out, half an answer
                pass
            if time.monotonic() - since > GONE_SECONDS:
                raise Gone("it does not answer")
            time.sleep(pause)
            pause = min(pause * 1.5, 5.0)

    def fetch(self, path: str, target: Path) -> bool:
        """Into a file, going on where a broken line left it. False: it is no longer to be had."""
        since = time.monotonic()
        with target.open("wb") as out:
            while time.monotonic() - since < GONE_SECONDS:
                try:
                    with self.open("GET", f"{path}&offset={out.tell()}", timeout=120) as answer:
                        whole = int(answer.headers["X-Size"])
                        while chunk := answer.read(READ):
                            out.write(chunk)
                            since = time.monotonic()
                    if out.tell() >= whole:
                        return True
                except urllib.error.HTTPError as exc:
                    if exc.code == 401:
                        raise Over from exc
                    if exc.code < 500:
                        return False
                except (OSError, ValueError, TypeError) as exc:
                    if getattr(exc, "errno", None) in (28, 122):  # this disk is full, not the line broken
                        raise
                time.sleep(1.0)
        return False


# --- one build -------------------------------------------------------------------------------------


def children(of: int) -> list[int]:
    """Every process below this one."""
    below: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                below.setdefault(int(Path(f"/proc/{entry}/stat").read_text().rpartition(")")[2].split()[1]), []).append(int(entry))
            except (OSError, ValueError, IndexError):
                pass
    found, look = [], [of]
    while look:
        look = [pid for parent in look for pid in below.get(parent, [])]
        found += look
    return found


class Build:
    def __init__(self, options: Options, top: Path) -> None:
        self.options, self.top = options, top
        self.id = secrets.token_hex(8)
        self.app = App()
        self.process: subprocess.Popen | None = None
        self.log = 0  # the attempt whose output is being shown
        self.shown = 0  # bytes of it
        self.failed = ""  # result files that did not come back
        self.patterns: list[str] = []  # of the result files, from the top of the clone
        self.said, self.said_at = ("", ""), 0.0  # the last line about why it waits: the reason, more about it

    def run(self, spec: dict[str, Any]) -> int:
        self.patterns = spec["results"]
        begun = time.monotonic()
        state = self.app.ask("POST", "", {"id": self.id, **spec})
        self.log = state["log"]
        while True:
            if state.get("no_server"):
                return not_run(state["reason"], bool(self.shown))
            if state["do"] == "local":
                if self.options.no_local:  # an app from before that option
                    self.cancel()
                    return not_run("no build server takes it.", bool(self.shown))
                return self.here()
            if state["do"] == "results":
                self.results(state)
            elif state["do"] == "done":
                self.show(state["log_path"], None)
                return self.ended(state)
            elif not state["running"] and time.monotonic() - begun > SAY_WAITING_SECONDS:
                self.waits(state["reason"] or "waiting for its turn", state.get("detail", ""))
            chunk = self.read(state["log_path"])
            if len(chunk) < READ:
                time.sleep(RUNNING_SECONDS if state["running"] else WAITING_SECONDS if self.said_at else 0.5)
            state = self.app.ask("GET", f"/{self.id}")
            self.show(state["log_path"], chunk, state["log"])

    def waits(self, reason: str, detail: str) -> None:
        """Why, when that is new. Its place changes all the time: said again only now and then, as a sign of life."""
        since = time.monotonic() - self.said_at if self.said_at else SAY_AGAIN_SECONDS
        if since >= (SAY_CHANGED_SECONDS if reason != self.said[0] else SAY_AGAIN_SECONDS) and (reason, detail) != self.said:
            self.said, self.said_at = (reason, detail), time.monotonic()
            say(f"{reason} {detail}".strip())

    def read(self, path: str) -> bytes:
        try:
            with open(path, "rb") as fh:
                fh.seek(self.shown)
                return fh.read(READ)
        except OSError:
            return b""

    def show(self, path: str, chunk: bytes | None, log: int | None = None) -> None:
        """What was read counts only if the output had not begun anew by the time the app was asked after it."""
        if log is not None and log != self.log:
            if self.shown:
                say("starting again; the output above does not count")
            self.log, self.shown = log, 0
            return
        while chunk is None or chunk:
            data = self.read(path) if chunk is None else chunk
            if not data:
                return
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
            self.shown += len(data)
            if chunk is not None:
                return

    def results(self, state: dict[str, Any]) -> None:
        self.failed = state["results_error"]
        for pattern in state["results_missing"]:
            say(f"no file for --result {pattern}")
        if not self.failed:
            with tempfile.TemporaryDirectory(prefix=f"{NAME}-") as folder:
                archive = Path(folder) / "results.tar.gz"
                try:
                    if not self.app.fetch(f"/{self.id}/results?log={state['log']}", archive):
                        time.sleep(RUNNING_SECONDS)
                        return  # its server went away meanwhile: the next answer says how it goes on
                    if refused := unpack(archive, self.top, self.patterns):
                        self.failed = f"not written: {', '.join(refused[:10])}"
                except (OSError, tarfile.TarError, EOFError) as exc:
                    self.failed = f"the result files could not be written: {exc}"
        try:
            self.app.ask("POST", f"/{self.id}/end", {"log": state["log"]})
        except Gone:
            pass

    def ended(self, state: dict[str, Any]) -> int:
        if state["end"] != "exited":
            say(f"ended without a result. {state['reason']}")
            return 130 if state["end"] == "stopped" else 1
        if self.failed:
            say(self.failed)
        return state["exit_code"] or (1 if self.failed else 0)

    def here(self) -> int:
        """Its turn on the runner: the command runs as it would without PlainBoard, which is told how it ended."""
        try:
            self.process = subprocess.Popen(self.options.argv, env={**os.environ, **self.options.env, INSIDE: self.id})
        except OSError as exc:
            say(f"{self.options.argv[0]}: {exc.strerror}")
            code = 126 if isinstance(exc, PermissionError) else 127
        else:
            while True:
                try:
                    code = self.process.wait(LOCAL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    state = self.heard()
                    if state and state["do"] == "done":
                        self.kill()
                        return self.ended(state)
            code = 128 - code if code < 0 else code
        self.process = None
        for _ in range(5):
            try:
                with self.app.open("POST", f"/{self.id}/end", {"exit_code": code}):
                    break
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    break
            except OSError:
                pass
            time.sleep(2)
        return code

    def heard(self) -> dict[str, Any] | None:
        """Without waiting for an app that is away: the command goes on meanwhile."""
        try:
            with self.app.open("GET", f"/{self.id}", timeout=10) as answer:
                return json.load(answer)
        except (OSError, ValueError):
            return None

    def kill(self) -> None:
        if self.process is None:
            return
        for number, seconds in ((signal.SIGTERM, STOP_SECONDS), (signal.SIGKILL, 2.0)):
            for pid in children(os.getpid()):
                try:
                    os.kill(pid, number)
                except OSError:
                    pass
            try:
                self.process.wait(seconds)
                break
            except subprocess.TimeoutExpired:
                pass
        self.process = None

    def cancel(self) -> None:
        for _ in range(2):
            try:
                with self.app.open("DELETE", f"/{self.id}", timeout=5):
                    return
            except urllib.error.HTTPError:
                return
            except OSError:
                pass


def directly(options: Options) -> NoReturn:
    try:
        os.execvpe(options.argv[0], options.argv, {**os.environ, **options.env, INSIDE: "here"})
    except OSError as exc:
        say(f"{options.argv[0]}: {exc.strerror}")
        sys.exit(126 if isinstance(exc, PermissionError) else 127)


def main(args: list[str]) -> int:
    if args[:1] in (["-h"], ["--help"]):
        os.execve("/bin/sh", ["sh", "-c", wrapper(), NAME, "--help"], {**os.environ, INSIDE: "help"})
    try:
        options = Options(args)
    except Usage as exc:
        say(str(exc))
        return 2
    workspace = Path(os.environ.get(WORKSPACE) or "/nowhere")
    if not os.environ.get(TOKEN) or not os.environ.get(URL) or (found := place(workspace)) is None:
        if options.no_local:
            return not_run("this is no clone of your workspace.")
        directly(options)
    top, clone, subdir = found
    build = Build(options, top)

    def interrupted(number: int, _frame: Any) -> None:
        raise Interrupted(number)

    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, interrupted)
    try:
        spec: dict[str, Any] = {"command": options.line, "env": options.env, "subdir": "" if subdir == "." else subdir}
        spec["results"] = [through(from_top(pattern, top, subdir), top) for pattern in options.results]
        sources, why = [(clone, top)], ""
        for name in dict.fromkeys(options.neighbours):
            if name == clone:
                continue
            if "/" in name or not (workspace / name / ".git").exists():
                raise Usage(f"--with {name}: there is no such clone in {workspace}")
            sources.append((name, workspace / name))
        states = []
        for name, where in sources:
            try:
                states.append({"folder": name, "commit": snapshot(where)})
            except (OnlyHere, OSError) as exc:
                why = why or f"{name} can't be built elsewhere: {exc}"[:300]
                states.append({"folder": name, "commit": "0" * 40})
        if options.no_local:
            if why:
                return not_run(f"{why}.")
            spec["no_local"] = True
        return build.run({**spec, "sources": states, "here": why})
    except Usage as exc:
        say(str(exc))
        return 2
    except Over:
        say("stopped: the turn or job it belongs to is over")
        return 130
    except Gone as exc:
        # Before anything ran this is an app that does not build on servers; after that it was lost for long.
        if options.no_local:
            build.cancel()
            return not_run(f"PlainBoard gives it to no build server ({exc}).", bool(build.shown))
        if build.shown:
            say(f"PlainBoard is gone ({exc}): starting again here; the output above does not count")
        build.cancel()
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_DFL)
        directly(options)
    except (Interrupted, BrokenPipeError) as exc:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN)
        build.kill()
        build.cancel()
        if isinstance(exc, BrokenPipeError):  # e.g. "| head": nobody reads on
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            return 141
        return 128 + exc.number


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
