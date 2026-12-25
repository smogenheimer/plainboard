"""``pb-build`` as an agent calls it: the installed script as a process of its own, against a stand-in for the app."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from plainboard_runner import build_command

GIT = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "init.defaultBranch=main"]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.rstrip("\n")


class App:
    """Answers what the test says: ``script`` gets the number of the question and gives an AgentBuildOut."""

    def __init__(self, tmp_path: Path) -> None:
        self.log = tmp_path / "build.log"
        self.log.write_bytes(b"")
        self.spec: dict = {}
        self.posts: list[dict] = []
        self.ended: list[dict] = []
        self.cancelled = threading.Event()
        self.asked = 0
        self.archive = b""
        self.fail = 0  # so many answers are an error of the app's, as while it restarts
        self.script = lambda n: {"do": "done", "end": "exited", "exit_code": 0}
        self.status = 200
        app = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self, body: dict | bytes, status: int = 200, **headers: str) -> None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for name, value in {"Content-Length": str(len(data)), **headers}.items():
                    self.send_header(name.replace("_", "-"), value)
                self.end_headers()
                self.wfile.write(data)

            def body(self) -> dict:
                return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

            def state(self) -> None:
                state = {"do": "wait", "running": True, "log": 1, "log_path": str(app.log), "end": None, "exit_code": None, "results_missing": [], "results_error": "", "reason": ""}
                state |= app.script(app.asked)
                app.asked += 1
                self.answer(state)

            def do_POST(self) -> None:
                body = self.body()
                assert self.headers["Authorization"] == "Bearer t0ken"
                if self.path.endswith("/end"):
                    app.ended.append(body)
                    return self.answer({})
                app.posts.append(body)
                if app.status != 200:
                    return self.answer({}, app.status)
                if app.fail:
                    app.fail -= 1
                    return self.answer({}, 502)
                app.spec = body
                return self.state()

            def do_GET(self) -> None:
                if "/results?" in self.path:
                    offset = int(self.path.rpartition("offset=")[2])
                    piece = app.archive[offset : offset + 100]  # the line breaks again and again
                    return self.answer(piece, X_Size=str(len(app.archive)))
                return self.state()

            def do_DELETE(self) -> None:
                app.cancelled.set()
                self.answer({})

            def log_message(self, *args) -> None: ...

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """An agent's workspace with a clone, the command on its PATH, and the app."""

    class Desk:
        def __init__(self) -> None:
            self.app = App(tmp_path)
            self.workspace = tmp_path / "ws"
            self.repo = self.clone("api")
            monkeypatch.setenv("PLAINBOARD_COMMANDS", str(tmp_path / "bin"))
            build_command.install()
            self.env = {
                **os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "PLAINBOARD_BUILDS": "t0ken", "PLAINBOARD_WORKSPACE": str(self.workspace),
                "PLAINBOARD_BUILDS_URL": f"http://127.0.0.1:{self.app.server.server_port}",
            }  # fmt: skip
            self.env.pop("PLAINBOARD_BUILD", None)

        def clone(self, name: str) -> Path:
            repo = self.workspace / name
            repo.mkdir(parents=True)
            git(repo, "init", "-q")
            (repo / "kept.txt").write_text("kept\n")
            (repo / "gone.txt").write_text("gone\n")
            (repo / ".gitignore").write_text("target/\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            return repo

        def start(self, *args: str, cwd: Path | None = None, **env: str) -> subprocess.Popen:
            return subprocess.Popen(["pb-build", *args], cwd=cwd or self.repo, env={**self.env, **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def run(self, *args: str, cwd: Path | None = None, **env: str) -> tuple[int, str, str]:
            process = self.start(*args, cwd=cwd, **env)
            out, err = process.communicate(timeout=40)
            return process.returncode, out, err

        def files(self, commit: str, repo: Path | None = None) -> dict[str, str]:
            repo = repo or self.repo
            return {name: git(repo, "show", f"{commit}:{name}") for name in git(repo, "ls-tree", "-r", "-z", "--name-only", commit).split("\0") if name and not (repo / name).is_dir()}

    made = Desk()
    yield made
    made.app.server.shutdown()


def packed(files: dict[str, str | tuple[str, str]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.mode = 0o755
            if isinstance(content, tuple):
                info.type, info.linkname = tarfile.SYMTYPE, content[1]
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content.encode()))
    return buffer.getvalue()


def test_an_archive_that_unfolds_to_more_than_allowed_is_not_written(tmp_path, monkeypatch):
    archive, top = tmp_path / "results.tar.gz", tmp_path / "top"
    top.mkdir()
    archive.write_bytes(packed({"small": "x", "large": "0" * 3_000_000}))
    monkeypatch.setattr(build_command, "UNFOLDED_MOST", 1_000_000)
    with pytest.raises(tarfile.TarError):
        build_command.unpack(archive, top, ["**"])
    assert [p.name for p in top.iterdir() if p.stat().st_size > 1] == []


def test_the_exact_state_goes_along_and_the_clone_stays_as_it_is(desk):
    repo = desk.repo
    (repo / "kept.txt").write_text("staged\n")
    git(repo, "add", "kept.txt")
    (repo / "kept.txt").write_text("changed\n")
    (repo / "gone.txt").unlink()
    (repo / "sub").mkdir()
    (repo / "sub/new ü.txt").write_text("new\n")
    (repo / "target").mkdir()
    (repo / "target/ignored").write_text("no")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(desk.clone("inner")), "libs/inner")
    (repo / "libs/inner/kept.txt").write_text("changed inside\n")
    other = desk.clone("lib")
    (other / "kept.txt").write_text("lib changed\n")

    def look() -> tuple:
        return tuple(git(repo, *args) for args in (("status", "--porcelain"), ("diff", "--cached"), ("for-each-ref",), ("stash", "list"), ("rev-parse", "HEAD")))

    before = look()
    desk.app.script = lambda n: {"do": "done", "end": "exited", "exit_code": 7} if n > 1 else {}
    desk.app.log.write_text("hello\n")
    code, out, err = desk.run("-w", "lib", "-r", "../target/app", "-e", "A=b c", "--", "make", "two words", cwd=repo / "sub")
    assert (code, out, err) == (7, "hello\n", "") and look() == before
    spec = desk.app.spec
    assert (spec["command"], spec["subdir"], spec["results"], spec["env"], spec["here"]) == ("make 'two words'", "sub", ["target/app"], {"A": "b c"}, "")
    assert [s["folder"] for s in spec["sources"]] == ["api", "lib"]
    files = desk.files(spec["sources"][0]["commit"])
    assert files["kept.txt"] == "changed" and "gone.txt" not in files and "target/ignored" not in files
    recorded = git(repo, "ls-tree", spec["sources"][0]["commit"], "libs/inner").split()[2]
    assert desk.files(recorded, repo / "libs/inner")["kept.txt"] == "changed inside"
    assert desk.files(spec["sources"][1]["commit"], other)["kept.txt"] == "lib changed"
    assert files["sub/new ü.txt"] == "new"
    first = spec["sources"][0]["commit"]
    desk.run("true")
    assert desk.app.spec["sources"][0]["commit"] == first  # the same state is the same commit
    git(repo, "worktree", "add", "-q", str(desk.workspace / "elsewhere"))
    desk.run("true", cwd=desk.workspace / "elsewhere")
    assert desk.app.spec["sources"] == [{"folder": "api", "commit": git(repo, "rev-parse", "HEAD")}]


def test_without_build_servers_the_command_simply_runs_here(desk):
    line = "echo \"$A\"; echo err >&2; exit 5"
    assert desk.run("-e", "A=1", "-r", "x", "-c", line, PLAINBOARD_BUILDS="") == (5, "1\n", "err\n")
    assert desk.run("-e", "A=1", "--", line, PLAINBOARD_BUILD="within") == (5, "1\n", "err\n")
    assert desk.app.posts == []
    desk.app.status = 404  # an app from before it, or the switch is off now
    assert desk.run("-e", "A=1", "--", line) == (5, "1\n", "err\n") and len(desk.app.posts) == 1
    assert desk.run("echo", "x", cwd=desk.workspace) == (0, "x\n", "") and len(desk.app.posts) == 1  # no clone of PlainBoard's
    assert desk.run("no-such-command", PLAINBOARD_BUILDS="")[0] == 127
    assert desk.run("--what", "x")[0] == desk.run("--what", "x", PLAINBOARD_BUILDS="")[0] == desk.run()[0] == 2
    assert "Usage: pb-build" in desk.run("--help")[1]
    for bad in ("../x", "/etc/passwd", ".git/hooks/pre-commit"):
        assert desk.run("-r", bad, "--", "true")[0] == 2


def test_output_of_a_lost_attempt_is_told_from_the_final_one(desk):
    app = desk.app
    app.fail = 1  # the app restarts just when the build is handed over

    def script(n: int) -> dict:
        if n == 0:
            app.log.write_text("error: half\n")
        if n == 2:
            app.log.write_text("")  # its server is gone
            return {"running": False, "log": 2}
        if n == 3:
            app.log.write_text("all fine\n")
        return {"log": 2 if n > 1 else 1, **({"do": "done", "end": "exited", "exit_code": 0} if n > 3 else {})}

    app.script = script
    process = desk.start("--", "make")
    out, err = process.communicate(timeout=30)
    assert process.returncode == 0 and out == "error: half\nall fine\n"
    assert err == "pb-build: starting again; the output above does not count\n"
    assert len(app.posts) == 2 and app.posts[0]["id"] == app.posts[1]["id"]  # asked twice, one build


def test_result_files_land_in_the_clone_and_nowhere_else(desk, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (desk.repo / "leads-out").symlink_to(outside)
    (desk.repo / "target").mkdir()
    (desk.repo / "target/app").write_text("old")
    (desk.repo / "target/trap").symlink_to(outside / "written")
    desk.app.archive = packed({
        "target/app": "new" * 200, "target/deep/er/x": "x", "target/trap": "a file of its own", "target/link": ("", "app"),
        "../escape": "1", "/tmp/pb-escape": "2", "leads-out/file": "3", ".git/hooks/pre-commit": "4", "out": ("", "../../outside"), "abs": ("", "/etc/passwd"),
    })  # fmt: skip
    desk.app.script = lambda n: {"do": "results", "results_missing": ["nope"]} if n < 1 or not desk.app.ended else {"do": "done", "end": "exited", "exit_code": 0}
    code, _, err = desk.run("-r", "target", "--", "make")
    assert (desk.repo / "target/app").read_text() == "new" * 200 and os.access(desk.repo / "target/app", os.X_OK)
    assert (desk.repo / "target/deep/er/x").read_text() == "x" and (desk.repo / "target/trap").read_text() == "a file of its own"
    assert os.readlink(desk.repo / "target/link") == "app"
    assert list(outside.iterdir()) == [] and not (desk.workspace / "escape").exists() and not Path("/tmp/pb-escape").exists()
    assert not (desk.repo / ".git/hooks/pre-commit").exists() and not (desk.repo / "out").is_symlink() and not (desk.repo / "abs").is_symlink()
    assert code == 1 and "not written: ../escape" in err and "no file for --result nope" in err  # what was asked for is not all there
    assert desk.app.ended == [{"log": 1}]


def test_result_files_follow_a_link_of_the_clone_the_pattern_spells_out(desk, tmp_path):
    builds, other = tmp_path / "builds", tmp_path / "other"
    (builds / "fast").mkdir(parents=True)
    other.mkdir()
    (desk.repo / ".gitignore").write_text("/target\n/other\n/hooks\n")
    (desk.repo / "target").symlink_to(builds)
    (desk.repo / "other").symlink_to(other)
    (desk.repo / "hooks").symlink_to(".git/hooks")
    (builds / "nested").symlink_to(other)
    desk.app.script = lambda n: {"do": "results"} if not desk.app.ended else {"do": "done", "end": "exited", "exit_code": 0}

    desk.app.archive = packed({"target/fast/app": "program"})
    code, _, err = desk.run("-r", "target/fast/app", "--", "make")
    assert code == 0 and err == "" and (builds / "fast/app").read_text() == "program" and (desk.repo / "target").is_symlink()
    assert "target" not in desk.files(desk.app.spec["sources"][0]["commit"])

    # An archive chooses neither another place behind the link nor another link.
    desk.app.ended.clear()
    desk.app.archive = packed({
        "target/fast/new": "1", "target/evil": "2", "target": ("", "kept.txt"), "target/fast/up": ("", "../../other"), "target/fast/in": ("", "../fast/new"),
        "other/evil": "3", "hooks/pre-commit": "4", "target/nested/evil": "5",
    })  # fmt: skip
    code, _, err = desk.run("-r", "target/fast", "-r", "hooks/*", "--", "make")
    assert code == 1 and sorted(p.name for p in (builds / "fast").iterdir()) == ["app", "in", "new"]
    assert sorted(p.name for p in builds.iterdir()) == ["fast", "nested"] and os.readlink(desk.repo / "target") == str(builds)
    assert list(other.iterdir()) == [] and not (desk.repo / ".git/hooks/pre-commit").exists()
    assert "target/evil (not asked for" in err and "other/evil (other is a symbolic link here" in err

    # The folder itself: its files are meant, not the link.
    desk.app.ended.clear()
    desk.app.archive = packed({"target/all": "x"})
    assert desk.run("-r", "target", "--", "make")[0] == 0 and (builds / "all").read_text() == "x"
    assert desk.app.spec["results"] == ["target/**"]


def test_links_of_an_archive_never_add_up_to_a_way_out(tmp_path):
    archive, top = tmp_path / "results.tar.gz", tmp_path / "top"
    top.mkdir()
    archive.write_bytes(packed({"a/d": ("", ".."), "target": ("", "a/d/.."), "fine": ("", "a/d")}))
    assert build_command.unpack(archive, top, ["**"]) == ["target (a link out of the repository)"]
    archive.write_bytes(packed({"target/x": "x"}))
    build_command.unpack(archive, top, ["target/x"])
    assert (top / "target/x").read_text() == "x" and not (tmp_path / "x").exists()


def test_on_the_runner_it_runs_in_the_clone_and_says_how_it_ended(desk, tmp_path):
    desk.app.script = lambda n: {"do": "local"}
    assert desk.run("-c", 'pwd; echo "$PLAINBOARD_BUILD" | wc -c; exit 9') == (9, f"{desk.repo}\n17\n", "")
    assert desk.app.ended == [{"exit_code": 9}] and not desk.app.cancelled.is_set()


@pytest.mark.parametrize("local", [False, True])
def test_an_interrupted_command_takes_its_build_with_it(desk, tmp_path, local):
    desk.app.script = lambda n: {"do": "local"} if local else {}
    process = desk.start("-c", f"sleep 60 & echo $! > {tmp_path}/pid; wait")
    deadline = time.monotonic() + 10
    while desk.app.asked < 1 or (local and not (tmp_path / "pid").exists()):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    time.sleep(0.3)
    process.send_signal(signal.SIGTERM)
    assert process.wait(15) == 128 + signal.SIGTERM and desk.app.cancelled.is_set()
    if local:
        status = Path(f"/proc/{(tmp_path / 'pid').read_text().strip()}/status")
        assert not status.exists() or "State:\tZ" in status.read_text()  # over, at most not yet collected


def test_a_cancelled_build_and_a_turn_that_is_over_end_it(desk):
    desk.app.script = lambda n: {"do": "done", "end": "stopped", "reason": "Cancelled by Ada."}
    code, _, err = desk.run("make")
    assert code == 130 and "Cancelled by Ada." in err
    desk.app.status = 401
    assert desk.run("make")[0] == 130


def test_a_checkout_does_not_take_over_the_machines_command(monkeypatch, tmp_path):
    monkeypatch.delenv("PLAINBOARD_COMMANDS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    build_command.install()
    assert list(tmp_path.iterdir()) == []
    assert sys.executable in build_command.wrapper(sys.executable, "x")


def test_a_waiting_command_says_why_and_again_only_when_that_changed(monkeypatch, capsys):
    now = [1000.0]
    monkeypatch.setattr(build_command.time, "monotonic", lambda: now[0])
    monkeypatch.setenv("PLAINBOARD_BUILDS_URL", "http://127.0.0.1:9")
    build = build_command.Build(build_command.Options(["make"]), Path("/"))
    for seconds, reason, detail in ((0, "Full.", "Place 3."), (5, "Full.", "Place 2."), (5, "Busy.", ""), (55, "Busy.", ""), (300, "Busy.", "Place 1."), (301, "Busy.", "Place 1."), (900, "Busy.", "Place 1.")):
        now[0] += seconds
        build.waits(reason, detail)
    assert capsys.readouterr().err.splitlines() == ["pb-build: Full. Place 3.", "pb-build: Busy.", "pb-build: Busy. Place 1."]


def test_no_local_ends_with_its_own_code_instead_of_running_here(desk):
    app, made = desk.app, desk.repo / "made"
    call = ("--no-local", "--", "touch", "made")
    app.script = lambda n: {"do": "done", "end": "stopped", "no_server": True, "reason": "No server."}
    assert desk.run(*call) == (69, "", "pb-build: not run (--no-local): No server.\n") and app.spec["no_local"] is True
    app.script = lambda n: {"do": "local"}  # an app that does not know the option
    assert desk.run(*call)[0] == 69 and app.cancelled.is_set()
    app.status = 404
    assert desk.run(*call)[0] == desk.run(*call, PLAINBOARD_BUILDS="")[0] == desk.run(*call, cwd=desk.workspace)[0] == 69
    assert not made.exists() and "exit code 69" in desk.run("--help")[1]
    assert desk.run(*call, PLAINBOARD_BUILD="within") == (0, "", "") and made.exists()
    app.status, app.script = 200, lambda n: {"do": "done", "end": "exited", "exit_code": 3}
    assert desk.run("make")[0] == 3 and "no_local" not in app.spec
