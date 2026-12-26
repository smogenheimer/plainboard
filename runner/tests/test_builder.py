"""The builder of a build server, with a Docker that runs its containers' commands as local processes."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import tarfile
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

import pytest
from plainboard_protocol.builds import BuildEnvironment, BuilderLimits, BuildPackSpec, BuildPlace, BuildSpec

from plainboard_runner import build_source, trains
from plainboard_runner.builder import checkout, config, engine, output, space
from plainboard_runner.builder.docker import DockerError
from plainboard_runner.builder.space import GB, MB

GIT = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "init.defaultBranch=main"]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(work: Path, files: dict[str, str]) -> str:
    for name, content in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content)
    git(work, "add", "-A")
    git(work, "commit", "-q", "--allow-empty", "-m", "work")
    return git(work, "rev-parse", "HEAD")


class FakeDocker:
    """Containers are processes; the paths of their mounts are replaced by the folders behind them. It
    outlives an engine, as Docker outlives the builder."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.own = engine.own_container()
        self.boxes: dict[str, dict] = {}
        self.made_images: dict[str, dict] = {}
        self.networks: set[str] = set()
        self.specs: list[dict] = []  # every container ever made
        self.committed: list[str] = []
        self.pullable: dict[str, Path] = {}  # an image that never ends coming -> where it is written to

    async def aclose(self) -> None: ...

    async def info(self) -> dict:
        return {"NCPU": 4, "MemTotal": 8 * GB, "Architecture": "x86_64"}

    async def create(self, name: str, spec: dict) -> str:
        self.specs.append(json.loads(json.dumps(spec)))
        self.boxes[name] = {"spec": spec, "proc": None, "ended": None, "oom": False, "size": 0}
        return name

    async def start(self, container: str) -> None:
        box = self.boxes[container]
        spec = box["spec"]
        network = spec["HostConfig"]["NetworkMode"]
        if network != "none" and network not in self.networks:
            raise DockerError(404, f"network {network} not found")
        mounts = sorted(((m["Target"], m["Source"]) for m in spec["HostConfig"]["Mounts"]), key=lambda m: -len(m[0]))

        def real(text: str) -> str:
            for target, source in mounts:
                text = re.sub(re.escape(target) + r"(?![\w.-])", lambda _m, s=source: s, text)
            return text

        env = {"PATH": os.environ["PATH"], **dict(real(e).split("=", 1) for e in spec["Env"]), "HOME": str(self.root / "home")}
        (self.root / "home").mkdir(exist_ok=True)
        box["began"] = time.time()
        box["proc"] = subprocess.Popen([real(a) for a in [*spec["Entrypoint"], *spec["Cmd"]]], cwd=real(spec["WorkingDir"]), env=env, start_new_session=True)

    async def inspect(self, container: str, size: bool = False) -> dict | None:
        box = self.boxes.get(container)
        if box is None:
            if container == self.own:
                return {"Image": "sha256:own", "Mounts": [{"Source": str(config.ROOT), "Destination": str(config.ROOT)}]}
            return None
        code = box["proc"].poll() if box["proc"] else None
        if code is not None and box["ended"] is None:
            box["ended"] = time.time()
        stamp = lambda at: datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "123Z")  # noqa: E731
        state = {"Status": "created" if box["proc"] is None else "running" if code is None else "exited", "ExitCode": abs(code or 0), "OOMKilled": box["oom"]}
        state |= {"StartedAt": stamp(box.get("began", time.time())), "FinishedAt": stamp(box["ended"]) if box["ended"] else "0001-01-01T00:00:00Z"}
        return {"Id": container, "State": state | {"Paused": box.get("paused", False)}, "SizeRw": box["size"]}

    async def stop(self, container: str, grace: int) -> None:
        proc = self.boxes[container]["proc"]
        self.send(container, signal.SIGTERM)
        try:
            await asyncio.to_thread(proc.wait, min(grace, 5))
        except subprocess.TimeoutExpired:  # as Docker does: a signal just before the command begins is lost
            self.send(container)
            await asyncio.to_thread(proc.wait, 10)

    def send(self, container: str, sig: signal.Signals = signal.SIGKILL) -> None:
        os.killpg(self.boxes[container]["proc"].pid, sig)
        self.boxes[container]["paused"] = False
        os.killpg(self.boxes[container]["proc"].pid, signal.SIGCONT)

    async def kill(self, container: str) -> None:
        self.send(container)

    async def pause(self, container: str) -> None:
        if box := self.boxes.get(container):
            box["paused"] = True
            with contextlib.suppress(ProcessLookupError):
                os.killpg(box["proc"].pid, signal.SIGSTOP)

    async def unpause(self, container: str) -> None:
        if box := self.boxes.get(container):
            box["paused"] = False
            with contextlib.suppress(ProcessLookupError):
                os.killpg(box["proc"].pid, signal.SIGCONT)

    async def remove(self, container: str) -> None:
        if (box := self.boxes.pop(container, None)) and box["proc"] and box["proc"].poll() is None:
            os.killpg(box["proc"].pid, signal.SIGKILL)
            box["proc"].wait()

    async def containers(self, label: str) -> list[dict]:
        return [{"Id": name, "Names": [f"/{name}"]} for name in self.boxes]

    async def stats(self, container: str) -> dict:
        wrote = [{"op": "read", "value": 9 * GB}, {"op": "write", "value": self.boxes[container].get("wrote", 0)}]
        return {"blkio_stats": {"io_service_bytes_recursive": wrote}, "memory_stats": {"usage": 300 * MB, "stats": {"inactive_file": 100 * MB}}, "cpu_stats": {"cpu_usage": {"total_usage": 2_500_000_000}}}

    async def ensure_network(self, name: str, labels: dict) -> None:
        self.networks.add(name)

    async def remove_network(self, name: str) -> None:
        self.networks.discard(name)

    async def image(self, name: str) -> dict | None:
        return {"Config": {"Labels": {}}} if name == "sha256:own" else self.made_images.get(name)

    async def images(self) -> list[dict]:
        made = [{"Id": tag, "RepoTags": [tag], "Size": 1010 * MB, "Labels": i["Config"]["Labels"]} for tag, i in self.made_images.items()]
        return [{"Id": "sha256:own", "RepoTags": [], "Size": 1000 * MB, "Labels": None}, *made]

    async def pull(self, name: str) -> None:
        if path := self.pullable.get(name):
            try:
                while True:
                    with path.open("ab") as fh:
                        fh.write(bytes(4 * MB))
                    await asyncio.sleep(0.05)
            finally:
                path.unlink()
        raise DockerError(404, "manifest unknown: not found")

    async def commit(self, container: str, repo: str, tag: str) -> None:
        self.committed.append(tag)
        self.made_images[f"{repo}:{tag}"] = {"Config": {"Labels": self.boxes[container]["spec"]["Labels"]}}

    async def remove_image(self, name: str) -> None:
        self.made_images.pop(name, None)

    def builds(self) -> list[str]:
        return [name for name in self.boxes if "-build-" in name]


@pytest.fixture
async def bench(tmp_path, monkeypatch):
    """A builder at work, and a runner's clone (a train's) with code for it."""

    class Bench:
        def __init__(self) -> None:
            self.docker = FakeDocker(tmp_path)
            self.work = tmp_path / "trains" / "t1"
            self.work.mkdir(parents=True)
            git(self.work, "init", "-q")
            self.count = 0
            self.engine = self.begin()

        def begin(self) -> engine.Engine:
            made = engine.Engine(self.docker)
            made.begin()
            return made

        async def restart(self) -> None:
            await self.engine.close()
            self.engine = self.begin()

        async def send(self, sha: str, project: int = 1) -> int:
            have = (await self.engine.heads(project, 7, [])).have
            size = 0

            async def chunks():
                nonlocal size
                async for chunk in await build_source.pack(BuildPackSpec(commit=sha, have=have, train="t1")):
                    size += len(chunk)
                    yield chunk

            await self.engine.receive(project, 7, sha, chunks())
            return size

        async def start(self, sha: str, command: str, project: int = 1, slot: str = "checks", **extra) -> str:
            self.count += 1
            build_id = f"{self.count:08x}"
            source = {"repository": 7, "folder": "api", "commit": sha}
            await self.engine.start(BuildSpec(id=build_id, project=project, slot=slot, sources=[source], cwd="api", command=command, memory_mb=512, **extra))
            return build_id

        async def until(self, build_id: str, phase: str = "ended", seconds: float = 20):
            for _ in range(int(seconds / 0.02)):
                if (state := self.engine.state(build_id)).phase == phase:
                    return state
                await asyncio.sleep(0.02)
            raise AssertionError(f"not {phase}: {state}")

        async def ready(self) -> None:
            async with asyncio.timeout(10):
                while not self.engine.status().ready:
                    await asyncio.sleep(0.02)

        async def settled(self) -> None:
            async with asyncio.timeout(10):
                while not self.engine.space.settled:
                    await asyncio.sleep(0.02)

        def output(self, build_id: str) -> str:
            return self.engine.read_output(build_id, 0, 1 << 20).decode()

        def slot(self, project: int = 1, slot: str = "checks") -> Path:
            return config.ROOT / "projects" / str(project) / "7" / slot

    monkeypatch.setattr(config, "ROOT", tmp_path / "builder")
    monkeypatch.setattr(trains, "trains_root", lambda: tmp_path / "trains")
    monkeypatch.setattr(engine, "POLL_SECONDS", 0.05)
    made = Bench()
    made.engine.set_limits(BuilderLimits(disk_free_gb=0))
    yield made
    for name in list(made.docker.boxes):
        await made.docker.remove(name)
    await made.engine.close()


async def test_a_build_runs_on_the_sent_code_and_the_next_one_stays_warm(bench):
    first = commit(bench.work, {"a.txt": "one\n", "same.txt": "same\n", ".gitignore": "target/\n"})
    await bench.send(first)
    build = await bench.start(first, 'cat a.txt; echo "$TOKEN"; mkdir target; echo built > target/x; echo left > junk; echo changed > same.txt; git log --oneline | wc -l; exit 3', env={"TOKEN": "s3cret-value"})
    state = await bench.until(build)
    assert (state.end, state.exit_code) == ("exited", 3)
    assert bench.output(build) == "one\ns3cret-value\n1\n"
    assert state.output_bytes == len(bench.output(build)) and bench.engine.read_output(build, 4, 6) == b"s3cret"
    assert (state.peak_memory_mb, state.cpu_seconds) == (200, 2.5)
    assert "s3cret" not in (config.ROOT / "builds" / build / "record.json").read_text()  # not kept longer than needed
    assert not bench.docker.boxes and not bench.docker.networks

    before = (bench.slot() / ".gitignore").stat().st_mtime_ns
    second = commit(bench.work, {"a.txt": "two\n"})
    await bench.send(second)
    build = await bench.start(second, "cat a.txt same.txt target/x; test ! -e junk; git status --porcelain; git log --oneline | wc -l")
    assert (await bench.until(build)).exit_code == 0
    assert bench.output(build) == "two\nsame\nbuilt\n2\n"  # what git ignores stays, what the build changed or left does not
    assert (bench.slot() / ".gitignore").stat().st_mtime_ns == before
    assert bench.engine.status().warm == {1: ["checks"]}


async def test_a_build_finds_the_refs_and_submodules_of_the_clone(bench, tmp_path):
    allow = ["-c", "protocol.file.allow=always"]
    deep, lib, work = tmp_path / "deep", tmp_path / "lib", bench.work
    for repository in (deep, lib):
        repository.mkdir()
        git(repository, "init", "-q")
    commit(deep, {"d.txt": "deep\n"})
    git(lib, *allow, "submodule", "--quiet", "add", str(deep), "in ner")
    commit(lib, {"l.txt": "lib 1\n", ".gitignore": "out\n"})
    git(lib, "tag", "-a", "v1", "-m", "v1")
    commit(work, {"a.txt": "a\n"})
    git(work, "tag", "-a", "r1", "-m", "r1")
    git(work, "tag", "content", git(work, "rev-parse", "HEAD:a.txt"))  # a tag of a file
    git(work, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(work, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(work, "remote", "add", "origin", "https://someone:t0ken@example.com/x/y.git")
    git(work, "config", "http.https://example.com/.extraHeader", "Authorization: Basic t0ken")
    git(work, *allow, "submodule", "--quiet", "add", str(lib), "libs/one")
    git(work, *allow, "submodule", "--quiet", "add", str(lib), "libs/absent")
    git(work, *allow, "submodule", "--quiet", "update", "--init", "--recursive", "libs/one")
    git(work, "submodule", "--quiet", "deinit", "-f", "libs/absent")
    first = commit(work, {"b.txt": "b\n"})

    async def build(sha: str, command: str, slot: str = "checks"):
        code = await build_source.describe(BuildPlace(commit=sha, train="t1"))
        assert not code.problem and "t0ken" not in code.model_dump_json()
        sent = 0
        for path, one in [("", code), *((s.path, s) for s in code.submodules)]:
            heads = await bench.engine.heads(1, 7, one.wanted(), path)
            missing = [x for x in one.wanted() if x not in heads.have]
            if missing:
                await bench.engine.receive(1, 7, one.commit, await build_source.pack(BuildPackSpec(commit=one.commit, more=missing, have=heads.have, train="t1", submodule=path or None)), path)
                sent += len(missing)
        bench.count += 1
        source = {"repository": 7, "folder": "api", **code.model_dump(exclude={"problem"})}
        spec = BuildSpec(id=f"{bench.count:08x}", project=1, slot=slot, sources=[source], cwd="api", command="set -e\n" + command, memory_mb=512)
        await bench.engine.start(spec)
        state = await bench.until(spec.id)
        assert (state.end, state.exit_code) == ("exited", 0), bench.output(spec.id)
        return bench.output(spec.id).splitlines(), sent

    show = "git for-each-ref --format='%(refname) %(objectname) %(symref)'; git symbolic-ref HEAD; git describe; git diff --stat origin/main... | tail -1; git status --porcelain"
    show += "; cat 'libs/one/in ner/d.txt'; git -C libs/one describe; git submodule status --recursive; git remote get-url origin; ls libs/absent"
    said, _ = await build(first, show + "; git submodule --quiet update --init libs/one; echo warm > libs/one/out; echo junk > libs/one/junk; echo x > libs/absent/x")
    here = subprocess.run(["sh", "-c", show], cwd=work, capture_output=True, text=True).stdout.replace("someone:t0ken@", "").splitlines()
    assert said == here and "refs/heads/main" in said and "deep" in said and "v1" in said
    for own in (bench.slot(), bench.slot() / "libs" / "one"):  # readers other than git's own insist on the header
        header, *refs = (own / ".git" / "packed-refs").read_text().splitlines()
        assert header == "# pack-refs with: sorted " and refs == sorted(refs, key=lambda line: line.split(" ")[1].encode())
    assert "t0ken" not in "".join(p.read_text(errors="replace") for p in config.ROOT.rglob("*") if p.is_file() and not p.is_symlink())

    # Refs move and go, the submodule goes on: only that is sent, and what git ignores in it stays.
    git(work, "tag", "-d", "r1")
    git(work, "tag", "r2")
    git(work, "checkout", "-q", "-b", "other")
    third = commit(work / "libs" / "one", {"l.txt": "lib 2\n"})
    commit(work, {})
    git(work, "update-ref", "refs/remotes/origin/main", "main")
    git(work, "checkout", "-q", "--detach")
    second = git(work, "rev-parse", "HEAD")
    said, sent = await build(second, "git tag; git rev-parse origin/main main; git symbolic-ref HEAD || echo detached; cat libs/one/l.txt libs/one/out; ls libs/one libs/absent; git status --porcelain")
    assert said == ["content", "r2", first, first, "fatal: ref HEAD is not a symbolic ref", "detached", "lib 2", "warm", "libs/absent:", "", "libs/one:", "in ner", "l.txt", "out"]
    assert sent == 2 and third  # the two new commits
    assert (await build(second, "true"))[1] == 0
    git(work, "rm", "-q", "-f", "libs/one")
    said, _ = await build(commit(work, {"libs/one": "a file now\n"}), "cat libs/one; git status --porcelain")
    assert said == ["a file now"]


async def test_what_a_server_cannot_have_is_said_before_the_build(bench):
    sha = commit(bench.work, {"a.bin": "x", "sub/.gitattributes": "*.bin filter=crypt\n"})
    place = BuildPlace(commit=sha, train="t1")
    assert not (await build_source.describe(place)).problem  # here too the files are as git has them
    git(bench.work, "config", "filter.crypt.smudge", "cat")
    assert "crypt" in (await build_source.describe(place)).problem
    git(bench.work, "config", "--unset", "filter.crypt.smudge")
    (bench.work / ".git" / "shallow").write_text(sha + "\n")
    assert "shallow" in (await build_source.describe(place)).problem


async def test_git_asking_for_a_sign_in_is_no_result_of_the_code(bench):
    sha = commit(bench.work, {"a.txt": "x"})
    await bench.send(sha)
    ask = "printf 'protocol=https\\nhost=example.com\\n\\n' | setsid git credential fill"
    state = await bench.until(await bench.start(sha, f"{ask} || exit 7"))
    assert state.end == "access" and state.exit_code is None
    state = await bench.until(await bench.start(sha, f"{ask} || true"))
    assert (state.end, state.exit_code) == ("exited", 0)
    state = await bench.until(await bench.start(sha, "git commit -q --allow-empty -m made && exit 7"))
    assert (state.end, state.exit_code) == ("exited", 7)


def test_an_address_is_told_without_its_sign_in():
    told = {
        "https://user:pw@example.com:8443/a/b.git?token=x": "https://example.com:8443/a/b.git",
        "https://ghp_token@github.com/a/b": "https://github.com/a/b",
        "ssh://git:pw@example.com/a": "ssh://git@example.com/a",
        "git@github.com:a/b.git": "git@github.com:a/b.git",
        "/home/agent/repo": "",
        "file:///home/agent/repo": "",
    }
    assert {url: build_source.public_url(url) for url in told} == told


async def test_the_container_of_a_build_has_no_rights_and_sees_only_its_project(bench):
    sha = commit(bench.work, {"a.txt": "x"})
    for project in (1, 2):
        await bench.send(sha, project)
    bench.engine.set_limits(BuilderLimits(disk_free_gb=0, memory_mb=600))
    one, two = await bench.start(sha, "sleep 0.5", 1, cpu_weight=200), await bench.start(sha, "sleep 0.5", 2)
    await asyncio.gather(bench.until(one), bench.until(two))
    specs = [s for s in bench.docker.specs if s["Labels"]["plainboard.kind"] == "build"]
    assert len({s["HostConfig"]["NetworkMode"] for s in specs}) == 2
    for spec in specs:
        host = spec["HostConfig"]
        assert spec["User"] == "1000:1000" and host["CapDrop"] == ["ALL"] and host["SecurityOpt"] == ["no-new-privileges"] and "Privileged" not in host
        assert host["Memory"] == host["MemorySwap"] == 512 * MB and host["PidsLimit"]
        project = spec["Labels"]["plainboard.project"]
        own = (str(config.ROOT / "projects" / project) + "/", str(config.ROOT / "builds" / spec["Labels"]["plainboard.build"]) + "/")
        assert all(m["Source"].startswith(own) for m in host["Mounts"])
        assert [m["Target"] for m in host["Mounts"] if m["ReadOnly"]] == ["/plainboard/git/7", "/usr/local/bin/pb-build"]
    assert [s["HostConfig"]["CpuShares"] for s in specs if s["Labels"]["plainboard.project"] == "1"] == [2048]
    assert all(s["HostConfig"]["NetworkMode"] == "none" for s in bench.docker.specs if s["Labels"]["plainboard.kind"] == "checkout")


async def test_only_what_is_missing_is_sent_and_a_broken_or_incomplete_pack_is_refused(bench):
    first = commit(bench.work, {"big.bin": os.urandom(200_000).hex()})
    whole = await bench.send(first)
    second = commit(bench.work, {"a.txt": "x"})
    with pytest.raises(engine.Missing):
        await bench.start(second, "true")
    assert await bench.send(second) < whole / 100
    assert set((await bench.engine.heads(1, 7, [first, "0" * 40])).have) == {first, second}

    from plainboard_runner.builder.store import BadPack

    async def pieces(data: bytes):
        yield data

    good = b"".join([c async for c in await build_source.pack(BuildPackSpec(commit=second, have=[first], train="t1"))])
    with pytest.raises(BadPack, match="not complete|read"):
        await bench.engine.receive(2, 7, second, pieces(good))  # project 2 has nothing this could build on
    with pytest.raises(BadPack):
        await bench.engine.receive(1, 7, second, pieces(good[:50]))
    assert (await bench.engine.heads(2, 7, [second])).have == []
    with pytest.raises(build_source.NoCommit):
        await build_source.pack(BuildPackSpec(commit="1" * 40, train="t1"))


async def test_a_restarted_builder_finds_its_builds_again(bench):
    sha = commit(bench.work, {"a.txt": "x"})
    await bench.send(sha)
    long = await bench.start(sha, "echo begun; sleep 1.5; echo done; exit 4")
    await bench.until(long, "running")
    killed = await bench.start(sha, "sleep 30", slot="agent-1")
    await bench.until(killed, "running")
    preparing = await bench.start(sha, "echo later", slot="agent-2")
    await bench.restart()
    assert set(bench.engine.known().builds) == {long, killed, preparing}
    bench.docker.send(next(n for n in bench.docker.builds() if killed in n))  # as when the server restarts
    state = await bench.until(long)
    assert (state.end, state.exit_code, bench.output(long)) == ("exited", 4, "begun\ndone\n")
    assert (await bench.until(killed)).end == "lost"
    assert (await bench.until(preparing)).exit_code == 0 and bench.output(preparing) == "later\n"
    await bench.restart()
    assert bench.engine.state(long).exit_code == 4  # until the app forgets it
    await bench.engine.forget(long)
    assert long not in bench.engine.builds and not (config.ROOT / "builds" / long).exists()


async def test_stopped_too_long_and_out_of_memory_are_no_result_of_the_code(bench):
    sha = commit(bench.work, {"a.txt": "x"})
    await bench.send(sha)
    build = await bench.start(sha, "sleep 30")
    await bench.until(build, "running")
    assert bench.engine.stop(build)
    state = await bench.until(build)
    assert (state.end, state.exit_code) == ("stopped", None)
    late = await bench.until(await bench.start(sha, "sleep 30", seconds=1))
    assert late.end == "stopped" and "Time limit" in late.detail
    build = await bench.start(sha, "sleep 0.5; exit 137")
    await bench.until(build, "running")
    bench.docker.boxes[bench.docker.builds()[0]]["oom"] = True
    assert (await bench.until(build)).end == "memory"
    queued = await bench.start(sha, "true")
    bench.engine.stop(queued)  # before its container began
    assert (await bench.until(queued)).end == "stopped"


async def test_an_image_is_prepared_once_and_its_failure_is_the_environments(bench):
    sha = commit(bench.work, {"a.txt": "x"})
    await bench.send(sha)
    env = BuildEnvironment(setup_script="echo installing; sleep 0.3")
    builds = [await bench.start(sha, "true", slot=f"agent-{n}", environment=env) for n in range(2)]
    ends = [await bench.until(b) for b in builds]
    assert [e.exit_code for e in ends] == [0, 0], ends
    assert len(bench.docker.committed) == 1
    assert [u["bytes"] for k, u in bench.engine.space.units.items() if k.startswith("image:")] == [10 * MB]  # without what it shares with PlainBoard's
    await bench.until(await bench.start(sha, "true", environment=env))
    assert len(bench.docker.committed) == 1
    broken = await bench.start(sha, "true", environment=BuildEnvironment(setup_script="echo no such package; exit 9"))
    state = await bench.until(broken)
    assert state.end == "environment" and "exit code 9" in state.detail and "no such package" in bench.output(broken)
    gone = await bench.until(await bench.start(sha, "true", environment=BuildEnvironment(image="nobody/nothing")))
    assert gone.end == "environment" and "can't be pulled" in gone.detail
    # One project's prepared image is no base for another's.
    taken = await bench.until(await bench.start(sha, "true", environment=BuildEnvironment(image=next(iter(bench.docker.made_images)))))
    assert taken.end == "environment"


async def test_the_disk_limit_drops_unused_caches_first_and_then_stops_the_growing_build(bench, monkeypatch):
    monkeypatch.setattr(space, "MIN_ROOM", 1 * MB)
    monkeypatch.setattr(space, "HEADROOM", 0)
    monkeypatch.setattr(engine, "MIN_GROWTH", 5 * MB)
    sha = commit(bench.work, {"a.txt": "x", ".gitignore": "out\n"})
    for project in (1, 2):
        await bench.send(sha, project)
    await bench.until(await bench.start(sha, "head -c 20000000 /dev/urandom > out", 2, "agent-1"))
    for _ in range(80):  # on ZFS a file takes nothing until it is written out
        await bench.engine.space.measure(["2/7/agent-1"])
        if bench.engine.space.bytes_of("2/7/agent-1") >= 19 * MB:
            break
        await asyncio.sleep(0.1)
    bench.engine.space.units["2/7/agent-1"]["at"] -= 10 * 86400

    # The statvfs of this machine moves with everything else on it: only the builder's own files count here.
    def disk() -> int:
        listed = subprocess.run(["find", str(config.ROOT), "-type", "f", "-printf", "%s\n"], capture_output=True, text=True).stdout
        return sum(map(int, listed.split()))

    bench.engine.space._shared = True
    monkeypatch.setattr(bench.engine.space, "_rooms", lambda: [1000 * GB - disk()])
    bench.engine.space.rebase()
    bench.engine.set_limits(BuilderLimits(disk_max_gb=1060 * MB / GB, disk_free_gb=0))
    quiet = await bench.start(sha, "sleep 3; echo fine", 1, "agent-1")
    build = await bench.start(sha, "while :; do head -c 4000000 /dev/urandom >> out; sleep 0.05; done", 1, "agent-2")
    state = await bench.until(build)
    assert state.end == "disk" and state.exit_code is None and state.disk_mb > 5
    assert not bench.slot(2, "agent-1").exists()  # unused for long: gone before any build was stopped
    assert not bench.slot(1, "agent-2").exists()
    assert (await bench.until(quiet)).exit_code == 0  # the other build goes on
    refused = await bench.until(await bench.start(sha, "true", disk_mb=500))
    assert refused.end == "disk" and "disk limit" in refused.detail


@pytest.fixture
async def small_disk(bench, monkeypatch):
    """The builder may use 60 MB more. Only its own files and ``other`` count, as on a file system of its own."""

    class Disk:
        other = 0
        most = 0

        def used(self) -> int:
            size = 0
            for folder, _folders, files in os.walk(config.ROOT):
                for name in files:
                    with contextlib.suppress(OSError):
                        size += os.lstat(os.path.join(folder, name)).st_size
            self.most = max(self.most, size)
            return size

    disk, s = Disk(), bench.engine.space
    monkeypatch.setattr(space, "MIN_ROOM", 1 * MB)
    monkeypatch.setattr(space, "HEADROOM", 0)
    monkeypatch.setattr(engine, "MIN_GROWTH", 5 * MB)
    await bench.ready()
    disk.sha = commit(bench.work, {"a.txt": "x", ".gitignore": "out\n"})
    await bench.send(disk.sha)
    await bench.settled()
    monkeypatch.setattr(space.Space, "_rooms", lambda self: [1000 * GB - disk.used() - disk.other])
    s._shared = True
    s.rebase()
    bench.engine.set_limits(BuilderLimits(disk_max_gb=(s.known() + 60 * MB) / GB, disk_free_gb=0))
    return disk


async def test_nothing_is_written_while_a_slow_measurement_finds_out_who_filled_the_disk(bench, small_disk, monkeypatch):
    measure = space.sizes

    def slow(*args, **kwargs):
        time.sleep(1.5)
        return measure(*args, **kwargs)

    monkeypatch.setattr(space, "sizes", slow)
    monkeypatch.setattr(engine, "SOON_SECONDS", 0)
    write = "while :; do head -c 1000000 /dev/urandom >> out; sleep {}; done"
    fast = await bench.start(small_disk.sha, write.format(0.01), slot="agent-1")
    slower = await bench.start(small_disk.sha, "for i in $(seq 25); do head -c 1000000 /dev/urandom >> out; sleep 0.1; done", slot="agent-2")
    state = await bench.until(fast)
    assert state.end == "disk" and state.disk_mb > 25
    assert (await bench.until(slower)).exit_code == 0  # it stood still meanwhile and goes on
    assert small_disk.most < (60 + 25) * MB  # both together wrote some 60 MB a second


async def test_who_fills_the_common_cache_is_stopped_and_not_who_shares_it(bench, small_disk):
    quiet = await bench.start(small_disk.sha, "sleep 3; echo fine", slot="agent-1")
    await bench.until(quiet, "running")
    build = await bench.start(small_disk.sha, "while :; do head -c 1000000 /dev/urandom >> $npm_config_cache-more; sleep 0.02; done", slot="agent-2")
    await bench.until(build, "running")
    bench.docker.boxes[next(name for name in bench.docker.builds() if name.endswith(build))]["wrote"] = GB
    assert (await bench.until(build)).end == "disk"
    assert (await bench.until(quiet)).exit_code == 0


async def test_what_others_write_stops_no_build(bench, small_disk):
    build = await bench.start(small_disk.sha, "for i in $(seq 40); do head -c 500000 /dev/urandom >> out; sleep 0.05; done")
    await bench.until(build, "running")
    for _ in range(30):
        small_disk.other += 40 * MB  # as fast as a build that would be stopped some time before the limit
        await asyncio.sleep(0.05)
    state = await bench.until(build)
    assert (state.end, state.exit_code) == ("exited", 0)


async def test_an_image_that_does_not_fit_is_not_pulled_to_its_end(bench, small_disk):
    bench.docker.pullable["huge"] = config.ROOT / "layer"
    quiet = await bench.start(small_disk.sha, "sleep 2; echo fine", slot="agent-1")
    state = await bench.until(await bench.start(small_disk.sha, "true", environment=BuildEnvironment(image="huge")))
    assert state.end == "disk" and "huge" in state.detail
    assert small_disk.most < 90 * MB and not bench.docker.pullable["huge"].exists()
    assert (await bench.until(quiet)).exit_code == 0


async def test_a_build_paused_by_the_former_process_goes_on(bench, small_disk):
    build = await bench.start(small_disk.sha, "sleep 0.5; echo fine")
    await bench.until(build, "running")
    await bench.docker.pause(bench.docker.builds()[0])
    await bench.restart()
    assert (await bench.until(build)).exit_code == 0


async def test_room_that_a_deletion_frees_later_is_no_credit_for_the_builds_that_run(bench, monkeypatch):
    await bench.ready()
    s, free, go = bench.engine.space, [1000 * MB], Event()
    await bench.settled()
    monkeypatch.setattr(s, "_rooms", lambda: list(free))
    monkeypatch.setattr(space, "_remove", lambda path: go.wait(20))
    s.begin("quiet")
    s.path("1/7/a").mkdir(parents=True)
    s.units["1/7/a"] = {"bytes": 100 * MB, "at": 0.0}
    before = s.total_used()
    try:
        dropping = asyncio.ensure_future(s._drop("1/7/a"))
        s.rebase()  # a measurement ends while the folder is still being deleted
        assert s.stale and s.total_used() == before
        s.set_layer("quiet", 10 * MB)
        free[0] -= 10 * MB
        assert s.total_used() == before + 10 * MB  # counted once
    finally:
        go.set()
    await dropping
    await bench.settled()
    free[0] += 100 * MB
    assert s.total_used() == before - 90 * MB
    free[0] -= 50 * MB
    assert s.total_used() == before - 40 * MB  # what is written now shows at once
    s.end("quiet")


async def test_cleaning_leaves_active_projects_their_share_and_what_is_in_use(bench, monkeypatch):
    monkeypatch.setattr(space, "HEADROOM", 0)
    await bench.ready()
    s = bench.engine.space
    now = time.time()
    # A big one with many folders, a small active one and one nobody built for a month.
    sizes = {"1/7/a": (40, 5), "1/7/b": (40, 4), "1/7/c": (40, 3), "2/7/a": (10, 60), "3/7/a": (5, 30 * 24 * 60), "1/7/held": (9, 900)}
    for key, (mb, minutes) in sizes.items():
        s.path(key).mkdir(parents=True, exist_ok=True)
        s.units[key] = {"bytes": mb * MB, "at": now - minutes * 60}
    s.holds["1/7/held"] += 1
    monkeypatch.setattr(s, "_rooms", lambda: [0])
    assert await s.clean(50 * MB) == 85 * MB
    assert set(s.units) >= {"1/7/c", "2/7/a", "1/7/held"} and not {"3/7/a", "1/7/a", "1/7/b"} & set(s.units)
    assert not s.path("1/7/a").exists() and s.path("2/7/a").exists()
    del s.units["1/7/held"]


async def test_a_deleted_project_leaves_nothing(bench):
    sha = commit(bench.work, {"a.txt": "x"})
    await bench.send(sha)
    build = await bench.start(sha, "sleep 30", environment=BuildEnvironment(setup_script="true"))
    await bench.until(build, "running")
    await bench.engine.forget_project(1)
    assert not bench.engine.builds and not bench.docker.boxes and not bench.docker.made_images and not bench.docker.networks
    assert list((config.ROOT / "projects").iterdir()) == []


async def test_the_self_test_says_why_a_server_is_not_ready(bench, monkeypatch):
    await bench.ready()
    status = bench.engine.status()
    assert (status.ready, status.problem, status.cpus, status.memory_mb) == (True, "", 4, 8192)
    monkeypatch.setattr(engine, "own_container", lambda: "somebody-else")
    await bench.engine.test()
    assert "own container" in bench.engine.status().problem


def test_hostile_code_and_a_hostile_build_write_nothing_outside(tmp_path):
    outside, work, tree, state = (tmp_path / n for n in ("outside", "work", "tree", "state"))
    for folder in (outside, work, tree, state):
        folder.mkdir()
    git(work, "init", "-q")
    first = commit(work, {"dir/file": "good", ".gitattributes": "* filter=evil\n"})
    for name in ("post-checkout", "post-index-change"):
        (tree / ".git" / "hooks").mkdir(parents=True, exist_ok=True)
        (tree / ".git" / "hooks" / name).write_text(f"#!/bin/sh\ntouch {outside}/hook\n")
        (tree / ".git" / "hooks" / name).chmod(0o755)
    (tree / ".git" / "config").write_text(f"[core]\n\tfsmonitor = touch {outside}/config\n[filter \"evil\"]\n\tsmudge = touch {outside}/filter\n")
    os.symlink(outside, tree / "dir")  # a build put a link where the code has a folder
    checkout.checkout(str(tree), str(state), str(work / ".git" / "objects"), {"commit": first})
    assert (tree / "dir").is_dir() and not (tree / "dir").is_symlink() and (tree / "dir" / "file").read_text() == "good"
    assert list(outside.iterdir()) == [] and not (tree / ".git" / "hooks").exists()

    # A folder without permissions and git's own state destroyed: it begins anew.
    (tree / "junk" / "deep").mkdir(parents=True)
    (tree / "junk" / "deep" / "x").write_text("")
    (tree / "junk" / "deep").chmod(0)
    (state / "index").write_text("broken")
    checkout.checkout(str(tree), str(state), str(work / ".git" / "objects"), {"commit": first})
    assert sorted(p.name for p in tree.iterdir()) == [".git", ".gitattributes", "dir"]
    assert git(tree, "status", "--porcelain") == "" and git(tree, "rev-parse", "HEAD") == first


def test_output_without_end_keeps_its_head_and_tail_and_gives_the_disk_back(tmp_path, monkeypatch):
    monkeypatch.setattr(output, "HEAD", 1024 * 1024)
    monkeypatch.setattr(output, "TAIL", 64 * 1024)
    path = tmp_path / "output"
    data = b"".join(b"line %08d\n" % n for n in range(400_000))
    path.write_bytes(data)
    os.sync()
    assert output.length(path, ended=False) == 1024 * 1024
    output.trim(path)
    whole = output.length(path, ended=True)
    text = b"".join(output.read(path, True, at, 100_000) for at in range(0, whole, 100_000))
    assert len(text) == whole and text.startswith(data[: 1024 * 1024]) and text.endswith(data[-64 * 1024 :]) and b"left out by PlainBoard" in text
    assert output.read(path, False, 1024 * 1024 - 5, 100) == data[1024 * 1024 - 5 : 1024 * 1024]


async def test_result_files_come_in_one_archive_and_no_link_leads_out_of_the_build(bench):
    sha = commit(bench.work, {"src/a.txt": "a", ".gitignore": "target/\n"})
    outside = bench.docker.root / "outside"
    outside.mkdir()
    (outside / "secret").write_text("not yours")
    await bench.send(sha)
    make = f"pwd; mkdir -p ../target/deep; echo built > ../target/app; chmod +x ../target/app; echo d > ../target/deep/d; ln -s app ../target/link; ln -s {outside} ../target/out; echo x > ../.git/hook"
    build = await bench.start(sha, make, subdir="src", results=["target", "target/out/secret", ".git/hook", "nothing/*"])
    state = await bench.until(build)
    assert (state.end, state.exit_code, state.results_error) == ("exited", 0, "") and bench.output(build).strip().endswith("/src")
    assert state.results_missing[1:] == [".git/hook", "nothing/*"]
    assert state.results_missing[0].startswith("target/out/secret (target/out is a symbolic link that leads out of the repository")
    data = bench.engine.read_results(build, 0, 1 << 20)
    assert len(data) == state.results_bytes
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        found = {m.name: (m.mode & 0o100, m.linkname) for m in tar}
        assert tar.extractfile("target/app").read() == b"built\n"
    assert found == {"target/app": (0o100, ""), "target/deep/d": (0, ""), "target/link": (0o100, "app"), "target/out": (0o100, str(outside))}  # the link itself: the other side refuses it

    large = await bench.start(sha, "head -c 3000000 /dev/zero > big; exit 4", results=["big"], results_max_mb=2)
    state = await bench.until(large)
    assert state.exit_code == 4 and "larger than 2 MB" in state.results_error and state.results_bytes == 0


async def test_result_files_come_through_a_link_only_where_it_is_spelled_out_and_stays_inside(bench):
    sha = commit(bench.work, {"a.txt": "a"})
    await bench.send(sha)
    make = "mkdir -p out/deep; echo built > out/app; echo d > out/deep/d; ln -s out target; ln -s . out/loop; ln -s .git inner; ln -s .. up"
    for patterns, names, missing in (
        (["target/app"], ["target/app"], []),
        (["target/**"], ["target/app", "target/deep/d", "target/loop"], []),
        (["target/*/d"], ["target/deep/d"], []),
        (["*/app"], ["out/app"], []),
        (["target"], ["target"], []),
        (["inner/HEAD", "up/*", "target/loop/gone"], [], ["inner/HEAD (inner is", "up/* (up is", "target/loop/gone"]),
    ):
        state = await bench.until(build := await bench.start(sha, make, results=patterns))
        assert (state.end, state.exit_code, state.results_error) == ("exited", 0, ""), bench.output(build)
        with tarfile.open(fileobj=io.BytesIO(bench.engine.read_results(build, 0, 1 << 20))) as tar:
            assert tar.getnames() == names
        assert len(state.results_missing) == len(missing) and all(said.startswith(start) for said, start in zip(state.results_missing, missing, strict=True))


async def test_a_script_of_the_project_may_use_the_command_within_a_build(bench):
    sha = commit(bench.work, {"a.txt": "x"})
    await bench.send(sha)
    build = await bench.start(sha, "sh /usr/local/bin/pb-build -r x -- echo 'two  words'", slot="agent-3")
    await bench.until(build)
    assert bench.output(build) == "two  words\n"
    env = next(s for s in bench.docker.specs if s["Labels"]["plainboard.kind"] == "build")["Env"]
    assert "GRADLE_USER_HOME=/plainboard/cache/gradle/agent-3" in env and "SCCACHE_DIR=/plainboard/cache/sccache" in env
