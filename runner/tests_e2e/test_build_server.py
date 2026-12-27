"""A build server with real Docker, end to end: deploy/build-server-compose.yml is started as a user would,
the builder connects to a stand-in for PlainBoard (the app's own tunnel on a bare WebSocket), and builds
run in real containers. Not part of the runner's suite: it needs Docker and controls it
(.github/workflows/build-server.yml). Run it only on a machine that is there for it."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import tarfile
import time
from pathlib import Path

import httpx
import pytest
from plainboard_protocol.builds import BuildPackSpec, BuildPlace, BuildSpec
from websockets.asyncio.server import serve

from plainboard_runner import build_command, build_source, trains

REPO = Path(__file__).resolve().parents[2]
ROOT = Path("/var/lib/plainboard-builder")
COMPOSE = ["docker", "compose", "-p", "builder-e2e", "-f", str(REPO / "deploy/build-server-compose.yml"), "-f", str(Path(__file__).with_name("compose.yml"))]
GB = 1024**3

pytestmark = pytest.mark.asyncio(loop_scope="module")


def _app_tunnel():
    """The app's end of the tunnel, without the app."""
    spec = importlib.util.spec_from_file_location("app_tunnel", REPO / "app/plainboard/orchestration/tunnel.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sh(*args: str, check: bool = True, **kwargs) -> str:
    done = subprocess.run(args, capture_output=True, text=True, **kwargs)
    assert not check or done.returncode == 0, f"{args}: {done.stdout}{done.stderr}"
    return done.stdout.strip()


class PlainBoard:
    """What the app does with a build server, as far as the builder sees it."""

    def __init__(self, work: Path) -> None:
        self.app = _app_tunnel()
        self.work = work
        self.tunnel = None
        self.hello: dict = {}
        self.count = 0
        self.http = httpx.AsyncClient(transport=self.app.TunnelTransport(lambda: self.tunnel), base_url="http://builder", timeout=120)

    async def connected(self, ws) -> None:
        assert ws.request.path == "/api/build-servers/connect" and ws.request.headers["Authorization"] == "Bearer pbb_e2e"
        hello = json.loads(await ws.recv())
        tunnel = self.app.Tunnel(ws.send)
        tunnel.flow = "flow" in hello["features"]

        async def ping() -> None:
            while True:
                await tunnel.send_json({"t": "ping"})
                await asyncio.sleep(10)

        pinger = asyncio.create_task(ping())
        self.hello, self.tunnel = hello, tunnel
        try:
            async for frame in ws:
                tunnel.feed(frame)
        finally:
            pinger.cancel()
            tunnel.close()

    async def until(self, what, seconds: float, pause: float = 0.3):
        """Until ``what`` gives something; a line that is down meanwhile is waited for."""
        end = time.monotonic() + seconds
        while True:
            try:
                if found := await what():
                    return found
            except httpx.TransportError:
                pass
            assert time.monotonic() < end, "not in time\n" + sh(*COMPOSE, "logs", "--tail", "60")
            await asyncio.sleep(pause)

    async def call(self, method: str, path: str, **kwargs) -> httpx.Response:
        response = await self.http.request(method, path, **kwargs)
        assert response.status_code < 300, response.text
        return response

    async def ready(self) -> dict:
        async def look():
            status = (await self.call("GET", "/status")).json()
            return status["ready"] and status

        return await self.until(look, 90)

    def commit(self, name: str, files: dict[str, bytes | str]) -> str:
        """A commit in the clone ``name``, as a train's on the project's runner."""
        where = trains.folder(name)
        git = ["git", "-C", str(where), "-c", "user.name=Test", "-c", "user.email=test@example.com"]
        if not where.exists():
            where.mkdir(parents=True)
            sh(*git, "init", "-q", "-b", "main")
        for path, content in files.items():
            (where / path).write_bytes(content if isinstance(content, bytes) else content.encode())
        sh(*git, "add", "-A")
        sh(*git, "commit", "-q", "--allow-empty", "-m", "work")
        return sh(*git, "rev-parse", "HEAD")

    async def send(self, project: int, name: str, sha: str) -> None:
        have = (await self.call("POST", "/builds/heads", json={"project": project, "repository": 1, "commits": [sha]})).json()["have"]
        if sha not in have:
            pack = await build_source.pack(BuildPackSpec(commit=sha, have=have, train=name))
            await self.call("PUT", f"/builds/00000000/source?project={project}&repository=1&commit={sha}", content=pack)

    async def start(self, project: int, sha: str, command: str, slot: str = "checks", memory_mb: int = 1024, **extra) -> str:
        self.count += 1
        spec = BuildSpec(id=f"{self.count:08x}", project=project, slot=slot, sources=[{"repository": 1, "folder": "app", "commit": sha}], cwd="app", command=command, memory_mb=memory_mb, **extra)
        await self.call("POST", f"/builds/{spec.id}/start", json=spec.model_dump())
        return spec.id

    async def state(self, build: str) -> dict:
        return (await self.call("GET", "/builds")).json()["builds"][build]

    async def reach(self, build: str, phase: str = "ended", seconds: float = 90) -> dict:
        async def look():
            state = await self.state(build)
            return state["phase"] in (phase, "ended") and state

        state = await self.until(look, seconds)
        print(build, state)
        return state

    async def output(self, build: str) -> str:
        return (await self.call("GET", f"/builds/{build}/output?offset=0&limit=1000000")).text

    async def run(self, project: int, sha: str, command: str, **extra) -> tuple[dict, str]:
        build = await self.start(project, sha, command, **extra)
        return await self.reach(build), await self.output(build)

    def container(self, build: str) -> str:
        return sh("docker", "ps", "-q", "--filter", f"label=plainboard.build={build}")


@pytest.fixture(scope="module")
async def board(tmp_path_factory):
    work = tmp_path_factory.mktemp("runner")
    trains.trains_root = lambda: work
    made = PlainBoard(work)
    async with serve(made.connected, "0.0.0.0", 8765, max_size=None, compression=None):
        try:
            sh(*COMPOSE, "up", "-d")
            await made.ready()
            await made.call("PUT", "/limits", json={"disk_free_gb": 1})
            yield made
        finally:
            print(sh(*COMPOSE, "logs", "--tail", "200", check=False))
            sh(*COMPOSE, "down", "-t", "0", check=False)
            left = sh("docker", "ps", "-aq", "--filter", "label=plainboard.builder", check=False).split()
            if left:
                sh("docker", "rm", "-f", *left, check=False)


async def test_a_tiny_project_builds_warm_and_without_rights(board):
    assert (board.hello["role"], board.hello["features"]) == ("builder", ["flow", "agent_builds"])
    first = board.commit("a", {"main.c": 'int puts(const char*);int main(){puts("hello one");return 0;}\n', "Makefile": "app: main.c\n\tcc -o app main.c\n", ".gitignore": "app\n"})
    await board.send(1, "a", first)
    state, text = await board.run(1, first, "make && ./app && id -u && git log --oneline | wc -l; ls /var/run/docker.sock; sudo -n true; exit 3")
    assert (state["end"], state["exit_code"]) == ("exited", 3), text
    assert "hello one\n1000\n1\n" in text and "No such file" in text and "sudo" in text
    state, text = await board.run(1, first, "make; touch main.c")
    assert "up to date" in text  # what was built is still there
    second = board.commit("a", {"main.c": 'int puts(const char*);int main(){puts("hello two");return 0;}\n'})
    await board.send(1, "a", second)
    state, text = await board.run(1, second, "make && ./app; git status --porcelain; curl -sS -m 20 -o /dev/null -w '%{http_code}' https://github.com")
    assert state["exit_code"] == 0 and "hello two\n200" in text


async def test_an_agents_build_takes_uncommitted_work_along_and_brings_a_file_back(board, tmp_path):
    board.commit("dev", {"main.c": 'int puts(const char*);int main(){puts("committed");return 0;}\n', "old.txt": "x", "Makefile": "out/app: main.c\n\tmkdir -p out && cc -o out/app main.c\n", ".gitignore": "out/\n"})
    clone = trains.folder("dev")
    (clone / "main.c").write_text('int puts(const char*);int main(){puts("not committed");return 0;}\n')
    (clone / "old.txt").unlink()
    (clone / "new.txt").write_text("new")
    before = sh("git", "-C", str(clone), "status", "--porcelain")
    sha = build_command.snapshot(clone)
    assert sh("git", "-C", str(clone), "status", "--porcelain") == before
    await board.send(1, "dev", sha)
    # The command is there for the project's own scripts too, and only runs what it is given.
    state, text = await board.run(1, sha, "pwd; ls ..; pb-build -r x -- make -C .. && echo $GRADLE_USER_HOME", slot="agent-7", subdir="sub", results=["out/app", "none"])
    assert (state["end"], state["exit_code"], state["results_missing"], state["results_error"]) == ("exited", 0, ["none"], ""), text
    assert "/build/app/sub\n" in text and "new.txt" in text and "old.txt" not in text and "/plainboard/cache/gradle/agent-7" in text
    build = f"{board.count:08x}"
    archive = tmp_path / "results.tar.gz"
    archive.write_bytes((await board.call("GET", f"/builds/{build}/results?offset=0&limit=4000000")).content)
    assert archive.stat().st_size == state["results_bytes"] and build_command.unpack(archive, clone, ["out/app", "none"]) == []
    assert sh(str(clone / "out/app")) == "not committed"


async def test_a_build_sees_the_refs_and_submodules_of_the_clone(board, tmp_path):
    git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "protocol.file.allow=always"]
    lib = tmp_path / "lib"
    sh(*git, "init", "-q", "-b", "main", str(lib))
    (lib / "lib.txt").write_text("from the submodule\n")
    sh(*git, "-C", str(lib), "add", "-A")
    sh(*git, "-C", str(lib), "commit", "-q", "-m", "lib")
    sh(*git, "-C", str(lib), "tag", "-a", "lib-1", "-m", "lib-1")
    board.commit("refs", {"a.txt": "a\n"})
    where = str(trains.folder("refs"))
    sh(*git, "-C", where, "tag", "-a", "v1", "-m", "v1")
    sh(*git, "-C", where, "update-ref", "refs/remotes/origin/main", "HEAD")
    sh(*git, "-C", where, "remote", "add", "origin", "https://x:s3cret-token@github.com/plainboard-e2e/not-there.git")
    sh(*git, "-C", where, "submodule", "--quiet", "add", str(lib), "libs/lib")
    sha = board.commit("refs", {"b.txt": "b\n"})

    code = await build_source.describe(BuildPlace(commit=sha, train="refs"))
    for path, one in [("", code), *((s.path, s) for s in code.submodules)]:
        have = (await board.call("POST", "/builds/heads", json={"project": 6, "repository": 1, "commits": one.wanted(), "submodule": path})).json()["have"]
        pack = await build_source.pack(BuildPackSpec(commit=one.commit, more=one.wanted(), have=have, train="refs", submodule=path or None))
        await board.call("PUT", "/builds/00000000/source", params={"project": 6, "repository": 1, "commit": one.commit, "submodule": path}, content=pack)

    async def build(command: str) -> tuple[dict, str]:
        board.count += 1
        source = {"repository": 1, "folder": "app", **code.model_dump(exclude={"problem"})}
        spec = BuildSpec(id=f"{board.count:08x}", project=6, slot="checks", sources=[source], cwd="app", command=command, memory_mb=1024)
        await board.call("POST", f"/builds/{spec.id}/start", json=spec.model_dump())
        return await board.reach(spec.id), await board.output(spec.id)

    command = "git describe && git diff --name-only origin/main... && git merge-base HEAD origin/main && git symbolic-ref --short HEAD && cat libs/lib/lib.txt && git -C libs/lib describe && git status --porcelain"
    state, text = await build(command + " && git submodule --quiet update --init --recursive && git config --get remote.origin.url")
    assert state["exit_code"] == 0, text
    assert text == sh("sh", "-c", command, cwd=where) + "\nhttps://github.com/plainboard-e2e/not-there.git\n" and "lib-1" in text
    state, text = await build("git fetch origin")  # GitHub asks who we are
    assert (state["end"], state["exit_code"]) == ("access", None), text
    assert sh("sudo", "grep", "-rl", "s3cret-token", str(ROOT / "projects"), check=False) == ""
    await board.call("DELETE", "/projects/6")


async def test_a_large_pack_is_streamed_and_other_requests_go_on(board):
    board.commit("big", {})
    # Random data gets no smaller: without git trying to pack it (twice) the same 400 MB go over sooner.
    sh("git", "-C", str(trains.folder("big")), "config", "core.compression", "0")
    sh("git", "-C", str(trains.folder("big")), "config", "core.bigFileThreshold", "50m")
    big = board.commit("big", {f"{n}.bin": os.urandom(100_000_000) for n in range(4)})

    def peak() -> int:
        return max(int(line.split()[1]) for line in sh("docker", "exec", "plainboard-builder", "sh", "-c", "grep -h VmHWM /proc/[0-9]*/status").splitlines()) // 1024

    before, begun = peak(), time.monotonic()
    sending, slowest = asyncio.create_task(board.send(5, "big", big)), 0.0
    while not sending.done():
        began = time.monotonic()
        await board.call("GET", "/status")
        slowest = max(slowest, time.monotonic() - began)
        await asyncio.sleep(0.2)
    await sending
    print(f"400 MB in {time.monotonic() - begun:.0f} s: the builder's largest process {before} MB before, {peak()} MB after; slowest other request {slowest:.2f} s")
    assert peak() < before + 150 and slowest < 5
    broken = await board.http.put(f"/builds/00000000/source?project=5&repository=1&commit={'1' * 40}", content=os.urandom(3_000_000))
    assert broken.status_code == 422 and "pack" in broken.text
    state, text = await board.run(5, big, "du -sm --exclude=.git . | cut -f1")
    assert state["exit_code"] == 0 and int(text) >= 380
    await board.call("DELETE", "/projects/5")


async def test_a_project_sees_nothing_of_another_nor_the_builder(board):
    one = board.commit("a", {"secret-of-a.txt": "only for A"})
    two = board.commit("b", {"b.txt": "b"})
    await board.send(1, "a", one)
    await board.send(2, "b", two)
    serving = await board.start(1, one, "echo cached > /plainboard/cache/secret-of-a.cache; python3 -m http.server 8000", slot="agent-1")
    await board.reach(serving, "running")
    address = sh("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", board.container(serving))
    builder = sh("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", "plainboard-builder")
    await asyncio.sleep(2)
    assert "secret-of-a.txt" in sh("curl", "-sS", "-m", "5", f"http://{address}:8000/")  # it does listen
    state, text = await board.run(
        2,
        two,
        "find / -name 'secret-of-a*' -not -path '/proc/*' 2>/dev/null; ls /build; "
        f"(curl -sS -m 5 http://{address}:8000/ && echo REACHED) & (curl -sS -m 5 http://{builder}:8090/status && echo REACHED) & wait; "
        "ls /var/lib/plainboard-builder /plainboard/git; touch /plainboard/git/1/x; echo end",
    )
    print(text)
    assert state["exit_code"] == 0 and text.endswith("end\n")
    assert "secret-of-a" not in text and "REACHED" not in text and "Read-only file system" in text
    await board.call("POST", f"/builds/{serving}/stop")
    assert (await board.reach(serving))["end"] == "stopped"


async def test_the_setup_script_makes_the_image_once(board):
    sha = board.commit("a", {"x": "x"})
    await board.send(1, "a", sha)
    environment = {"setup_script": "sudo install -m 755 /bin/true /usr/local/bin/project-tool\nmkdir -p ~/.tools && date +%s%N > ~/.tools/made"}
    first, made = await board.run(1, sha, "project-tool && cat ~/.tools/made", environment=environment)
    second, again = await board.run(1, sha, "project-tool && cat ~/.tools/made", environment=environment)
    assert first["exit_code"] == second["exit_code"] == 0 and made == again and int(made)
    broken, text = await board.run(1, sha, "true", environment={"setup_script": "echo about to fail; no-such-command"})
    assert broken["end"] == "environment" and "about to fail" in text and "no-such-command" in text
    # A project's own image: no bash, no sudo, another libc; the script runs as root, the build does not.
    own = {"image": "alpine:3.22", "setup_script": "sudo apk add --no-cache make\ntouch ~/mine"}
    state, text = await board.run(1, sha, "make --version | head -1; id -u; test -w ~/mine && echo writable", environment=own)
    assert state["exit_code"] == 0 and "GNU Make" in text and "1000\nwritable" in text
    gone, _ = await board.run(1, sha, "true", environment={"image": "alpine:no-such-tag"})
    assert gone["end"] == "environment"


async def test_out_of_memory_and_a_killed_container_are_the_machines_fault(board):
    sha = board.commit("a", {"x": "y"})
    await board.send(1, "a", sha)
    state, _ = await board.run(1, sha, "python3 -c 'x = bytearray(2_000_000_000)'", memory_mb=256)
    assert state["end"] == "memory"
    build = await board.start(1, sha, "sleep 60")
    await board.reach(build, "running")
    sh("docker", "kill", board.container(build))
    assert (await board.reach(build))["end"] == "lost"
    late = await board.start(1, sha, "trap 'echo cleaned up; exit 0' TERM; sleep 60 & wait", seconds=2)
    assert (await board.reach(late))["end"] == "stopped" and "cleaned up" in await board.output(late)


async def test_the_disk_limit_stops_the_build_that_grows(board):
    sha = board.commit("a", {"x": "z"})
    await board.send(1, "a", sha)
    used = (await board.call("GET", "/status")).json()["disk_used_gb"]
    await board.call("PUT", "/limits", json={"disk_free_gb": 1, "disk_max_gb": used + 1.5})
    quiet = await board.start(1, sha, "sleep 15; echo fine", slot="agent-1")
    for where in (".", "/tmp"):  # in its folder, and in the container's own layer
        grown = await board.start(1, sha, f"i=0; while :; do i=$((i+1)); head -c 50000000 /dev/zero | tr '\\0' x > {where}/grow$i; sleep 0.1; done", slot="agent-2")
        state = await board.reach(grown)
        status = (await board.call("GET", "/status")).json()
        print(f"limit {used + 1.5:.1f} GB, used after the stop {status['disk_used_gb']} GB")
        assert state["end"] == "disk" and state["exit_code"] is None and used - 0.3 < status["disk_used_gb"] < used + 1.5
        assert 1200 < state["disk_mb"] < 2000  # stopped soon after the limit
    assert (await board.reach(quiet))["exit_code"] == 0
    assert sh("sudo", "find", str(ROOT), "-name", "grow*") == ""
    await board.call("PUT", "/limits", json={"disk_free_gb": 1})


def _update() -> tuple[bytes, dict[str, str]]:
    """The code of this checkout as an update with another version, as the app sends it (services/runner_update.py)."""
    commit, buffer = "abcdef0123456789", io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:

        def add(name: str, content: bytes) -> None:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))

        add("COMMIT", commit.encode())
        for package, folder in (("plainboard_runner", REPO / "runner"), ("plainboard_protocol", REPO / "protocol")):
            for path in (folder / package).rglob("*.py"):
                add(path.relative_to(folder).as_posix(), path.read_bytes())
        for name, path in (("runner.toml", "runner/pyproject.toml"), ("protocol.toml", "protocol/pyproject.toml"), ("Dockerfile", "runner/Dockerfile"), ("launcher.py", "runner/launcher.py")):
            add(f"meta/{name}", (REPO / path).read_bytes())
    data = buffer.getvalue()
    return data, {"x-plainboard-sha256": hashlib.sha256(data).hexdigest(), "x-plainboard-commit": commit}


async def test_builds_go_on_while_the_builder_restarts_and_updates_itself(board):
    sha = board.commit("a", {"x": "again"})
    await board.send(1, "a", sha)
    build = await board.start(1, sha, "i=0; until [ -e /tmp/enough ]; do i=$((i+1)); echo line $i; sleep 1; done; echo $i lines; exit 5")
    await board.reach(build, "running")
    instance = board.hello["instance"]
    sh("docker", "restart", "-t", "5", "plainboard-builder")

    async def back():
        return board.hello["instance"] != instance and not board.tunnel.closed and board.hello

    await board.until(back, 60)
    assert (await board.state(build))["phase"] == "running"
    data, headers = _update()
    await board.call("POST", "/update", content=data, headers=headers)
    instance = board.hello["instance"]
    await board.call("POST", "/update/restart", json={"commit": headers["x-plainboard-commit"]})
    assert (await board.until(back, 60))["version"] == headers["x-plainboard-commit"]
    before = (await board.output(build)).count("\n")

    async def goes_on():
        return (await board.output(build)).count("\n") > before

    await board.until(goes_on, 30)
    sh("docker", "exec", board.container(build), "touch", "/tmp/enough")
    state = await board.reach(build)
    assert (state["end"], state["exit_code"]) == ("exited", 5)
    text = await board.output(build)
    count = int(text.splitlines()[-1].split()[0])
    assert text == "".join(f"line {i}\n" for i in range(1, count + 1)) + f"{count} lines\n"  # nothing missed, nothing twice
    await board.ready()


async def test_a_deleted_project_leaves_nothing(board):
    for project in (1, 2):
        await board.call("DELETE", f"/projects/{project}")
    assert sh("sudo", "ls", str(ROOT / "projects")) == ""
    assert sh("docker", "images", "-q", "--filter", "label=plainboard.builder") == ""
    assert sh("docker", "ps", "-aq", "--filter", "label=plainboard.builder") == "" and sh("docker", "network", "ls", "-q", "--filter", "label=plainboard.builder") == ""
