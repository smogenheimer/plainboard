"""Trains: several finished branches merged into one, so that one check run covers all of them.

Plain git in a clone of the runner's own, so it works with any git host. The app's watcher decides
what goes on a train and what happens after its checks; nothing here needs an agent."""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import logging
import shutil
import time
from pathlib import Path

from plainboard_protocol import SUMMARY_FILES, SUMMARY_SUBJECTS, BranchSummary, ChangedFile, CheckResult, Credentials, GitCommit, GitLogResult, GitLogSpec, GitPresentResult, GitPresentSpec, GitTag, GitTagsResult, GitTagsSpec, JobSpec, JobState, RepoSpec, TidyBranch, TidyResult, TidySpec, TrainCheckSpec, TrainLandSpec, TrainResult, TrainSpec

from . import deletions, jobs
from .workspace import WorkspaceError, config_args, git_env, run_cmd

log = logging.getLogger(__name__)


class CloneLock(asyncio.Lock):
    """Who works in a clone. ``wanted``: how many wait for it, so that what can wait gives way."""

    wanted = 0

    async def acquire(self) -> bool:
        self.wanted += 1
        try:
            return await super().acquire()
        finally:
            self.wanted -= 1


_locks: dict[str, CloneLock] = {}


def trains_root() -> Path:
    return Path.home() / ".plainboard" / "trains"


def folder(key: str) -> Path:
    return trains_root() / key


def _lock(key: str) -> CloneLock:
    return _locks.setdefault(key, CloneLock())


def clones() -> list[Path]:
    try:
        return sorted(p for p in trains_root().iterdir() if not p.is_symlink() and (p / ".git").is_dir())
    except OSError:
        return []


def in_use(where: Path) -> bool:
    """Someone works in the clone (``_lock``), or a check starts or runs there."""
    lock = _locks.get(where.name)
    return (lock is not None and lock.locked()) or deletions.beginning(where) or jobs.runs_in(where)


def last_checkout(where: Path) -> float:
    """When a train or check was last put into the clone (git writes the index then, never when it only fetches)."""
    try:
        return (where / ".git" / "index").stat().st_mtime
    except OSError:
        return 0.0


class Git:
    """git in the train's clone, with the repository's access."""

    def __init__(self, credentials: Credentials, remote: RepoSpec, cwd: Path | None):
        self.env = git_env(credentials)
        self.config = config_args(remote, credentials)
        self.cwd = cwd

    async def __call__(self, *args: str, timeout: float = 600) -> str:
        return await run_cmd(["git", *self.config, *args], cwd=self.cwd, env=self.env, timeout=timeout)

    def writing_to(self, objects: Path) -> Git:
        """The same clone, but new objects go to that folder instead of the clone."""
        assert self.cwd is not None
        objects.mkdir(parents=True, exist_ok=True)
        other = copy.copy(self)
        other.env = {**self.env, "GIT_OBJECT_DIRECTORY": str(objects), "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(self.cwd / ".git" / "objects")}
        return other

    async def ok(self, *args: str, timeout: float = 600) -> bool:
        try:
            await self(*args, timeout=timeout)
            return True
        except WorkspaceError:
            return False


async def remote_heads(git: Git, url: str) -> dict[str, str]:
    heads = {}
    for line in (await git("ls-remote", "--heads", url, timeout=120)).splitlines():
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/"):
            heads[ref.removeprefix("refs/heads/")] = sha.strip()
    return heads


async def default_branch(git: Git, url: str) -> str:
    for line in (await git("ls-remote", "--symref", url, "HEAD", timeout=120)).splitlines():
        if line.startswith("ref: refs/heads/"):
            return line.split("\t")[0].removeprefix("ref: refs/heads/")
    raise WorkspaceError("Could not find the repository's default branch")


async def branch_head(credentials: Credentials, remote: RepoSpec, branch: str) -> str | None:
    """The commit a branch points to on the remote; None if it is not there."""
    return (await remote_heads(Git(credentials, remote, None), remote.url)).get(branch)


CONFLICT_FILES_NAMED = 20
WARM_DAYS = 7  # a build folder of a train's clone is kept this long, then built anew (it only grows)


def warm_builds(where: Path, now: float | None = None) -> list[str]:
    """The build folders at the top of a train's clone that stay between trains: those their tool marked as its cache
    (``CACHEDIR.TAG``: cargo's target), so the check run builds incrementally instead of everything anew. The tool keeps
    them right itself. One older than ``WARM_DAYS`` goes with the clean, so it does not grow without end."""
    now = time.time() if now is None else now
    keep = []
    try:
        children = [p for p in where.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return []
    for child in children:
        try:
            if now - (child / "CACHEDIR.TAG").stat().st_mtime < WARM_DAYS * 86400:
                keep.append(child.name)
        except OSError:
            continue
    return sorted(keep)


def _files(listing: str) -> list[str]:
    return [name for name in listing.split("\0") if name]


async def assemble(spec: TrainSpec) -> TrainResult:
    """Merge the member branches, in order, onto the base branch. A branch that conflicts is left
    out; the others still go. With ``spec.github`` the result is pushed as the train's branch.

    A left-out branch is one of three: it conflicts with the base branch (``conflicts``: its author
    can resolve that), only with a branch before it on this train (``waits``: there is nothing to
    resolve until that one has landed), or it changes a file someone resolves a conflict in right
    now (``held``)."""
    where = folder(spec.key)
    url = spec.remote.url
    async with _lock(spec.key):
        git = await _clone(spec.credentials, spec.remote, where)
        heads = await remote_heads(git, url)
        base = spec.base or await default_branch(git, url)
        if base not in heads:
            raise WorkspaceError(f"Base branch {base} not found on the remote")
        result = TrainResult(base=base)
        members = []
        for branch in dict.fromkeys(spec.members):
            if branch not in heads:
                result.missing.append(branch)
            elif spec.skip_unchanged.get(branch) == heads[branch]:
                result.unchanged.append(branch)
            else:
                members.append(branch)
        refs = [f"+refs/heads/{name}:refs/remotes/origin/{name}" for name in (base, *members)]
        await git("fetch", "-q", "--no-tags", "origin", *refs)
        for branch in [m for m in members if m in spec.reviewed]:  # as fetched: a push after the look above counts too
            if (tip := await git("rev-parse", f"refs/remotes/origin/{branch}")) != spec.reviewed[branch]:
                members.remove(branch)
                result.moved[branch] = tip  # its review approved another commit
        await git.ok("merge", "--abort")  # a half-finished merge of an earlier attempt
        await git("checkout", "-q", "-f", "-B", spec.branch, f"refs/remotes/origin/{base}")
        await _clean(where)
        base_sha = await git("rev-parse", "HEAD")
        busy = set(spec.busy_files)
        for branch in members:
            before = await git("rev-parse", "HEAD")
            ref = f"refs/remotes/origin/{branch}"
            if busy and busy & set(_files(await git("diff", "--name-only", "-z", f"{base_sha}...{ref}"))):
                result.held.append(branch)
            elif not await git.ok("merge", "-q", "--no-ff", "--no-edit", "-m", merge_message(await _subjects(git, [ref])), ref):
                unmerged = _files(await git("diff", "--name-only", "-z", "--diff-filter=U"))
                if not await git.ok("merge", "--abort"):
                    await git("reset", "-q", "--hard", before)
                result.conflict_files[branch] = unmerged[:CONFLICT_FILES_NAMED]
                # With the base branch alone it may merge: then a branch before it on this train is in its way.
                alone = before != base_sha and await git.ok("merge-tree", "--write-tree", "--no-messages", base_sha, ref)
                (result.waits if alone else result.conflicts).append(branch)
            elif (after := await git("rev-parse", "HEAD")) != before or not await git.ok("merge-base", "--is-ancestor", ref, base_sha):
                result.merged[branch] = await git("rev-parse", ref)  # as fetched; also a branch that an earlier member already brought along
                if after != before:
                    result.summaries[branch] = await _summary(git, before, after)
            else:
                result.landed.append(branch)  # the base branch has it already
        result.head_sha = await git("rev-parse", "HEAD")
        if result.head_sha == base_sha:  # nothing new: nothing to check
            result.landed += list(result.merged)
            result.merged = {}
        elif spec.checked_heads is not None:
            checked = set(spec.checked_heads).intersection(result.merged.values())
            trees = (await git("rev-parse", "HEAD^{tree}", *(f"{sha}^{{tree}}" for sha in checked))).splitlines()
            result.needs_quick_check = trees[0] not in trees[1:]
        if spec.github and result.merged and not result.needs_quick_check:
            await git("push", "-q", "--force", "origin", f"{result.head_sha}:refs/heads/{spec.branch}")
        return result


async def _summary(git: Git, before: str, after: str) -> BranchSummary:
    """What a branch merged onto the train adds to it (``before..after``): changed files with line counts, commit subjects."""
    summary = BranchSummary()
    for line in (await git("diff", "--numstat", "-M", before, after)).splitlines():
        added, _, rest = line.partition("\t")
        deleted, _, path = rest.partition("\t")
        if not path:
            continue
        plus, minus = int(added) if added.isdigit() else 0, int(deleted) if deleted.isdigit() else 0  # "-": a binary file
        summary.file_count += 1
        summary.insertions += plus
        summary.deletions += minus
        if len(summary.files) < SUMMARY_FILES:
            summary.files.append(ChangedFile(path=path, added=plus, deleted=minus))
    out = await git("log", "--no-merges", f"-n{SUMMARY_SUBJECTS}", "--format=%s", f"{before}..{after}")
    summary.subjects = [s.strip() for s in out.splitlines() if s.strip()]
    return summary
async def _clean(where: Path) -> None:
    await deletions.starting(where)  # the lock is held: no cleanup begins there now, one under way is waited for
    keep = [f"--exclude=/{name}" for name in warm_builds(where)]
    await run_cmd(["git", "clean", "-q", "-fdx", *keep], cwd=where, env={})


async def start_check(spec: TrainCheckSpec) -> JobState:
    """The repository's check command, in the clone that holds the assembled train. It runs as a job:
    the app polls for its end like for any other."""
    where = folder(spec.key)
    if not (where / ".git").exists():
        raise WorkspaceError("The train has not been assembled on this runner")
    with deletions.begin(where):
        if not await deletions.starting(where, jobs.CLEANUP_WAIT):
            raise WorkspaceError("PlainBoard still deletes build outputs in this clone because the disk is short: start the check again in a minute")
        if spec.clean_head:
            async with _lock(spec.key):
                await run_cmd(["git", "checkout", "-q", "-f", "--detach", spec.clean_head], cwd=where, env={})
                await _clean(where)
        return await jobs.start(JobSpec(id=spec.id, command=spec.command, workspace=str(where), credentials=spec.credentials, env={"PLAINBOARD_BUILD": spec.id}), cwd=where)


async def land(spec: TrainLandSpec) -> CheckResult:
    """Push the checked train to the base branch. Not forced: if the base branch moved meanwhile the
    push is refused, and the train has to be assembled and checked again."""
    where = folder(spec.key)
    if not (where / ".git").exists():
        return CheckResult(ok=False, detail="The train has not been assembled on this runner")
    async with _lock(spec.key):
        git = Git(spec.credentials, spec.remote, where)
        if not await git.ok("cat-file", "-e", f"{spec.head_sha}^{{commit}}"):
            await git.ok("fetch", "-q", "--no-tags", "origin", spec.head_sha)  # built elsewhere: the push names what is missing
        try:
            await git("push", "-q", "origin", f"{spec.head_sha}:refs/heads/{spec.base}", timeout=300)
        except WorkspaceError as exc:
            return CheckResult(ok=False, detail=str(exc)[-600:])
        await _remove(git, spec.delete_branches)
        return CheckResult(ok=True, detail="pushed")


async def restack(credentials: Credentials, remote: RepoSpec, key: str, base: str, squashed: str, branches: list[str]) -> list[str]:
    """After a train was squashed onto the base branch: move the branches that build on its commits
    onto the squash commit, so they do not conflict with their own history. Only their own commits
    are replayed (those after ``squashed``, the train's head); the push is leased on what was read,
    so commits pushed to a branch meanwhile are not lost. One that does not replay cleanly stays as
    it is. The branches that moved."""
    where = folder(key)
    if not (where / ".git").exists() or not branches:
        return []
    moved = []
    async with _lock(key):
        git = Git(credentials, remote, where)
        await git("fetch", "-q", "--no-tags", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
        if not await git.ok("cat-file", "-e", f"{squashed}^{{commit}}") and not await git.ok("fetch", "-q", "--no-tags", "origin", squashed):
            return []
        tip = f"refs/remotes/origin/{base}"
        for branch in dict.fromkeys(branches):
            ref = f"refs/remotes/origin/{branch}"
            if not await git.ok("fetch", "-q", "--no-tags", "origin", f"+refs/heads/{branch}:{ref}"):
                continue  # not on the remote
            head = await git("rev-parse", ref)
            if await git.ok("merge-base", "--is-ancestor", head, squashed):
                continue  # nothing of its own after the train
            try:
                shared = await git("merge-base", head, squashed)
            except WorkspaceError:
                continue  # no common history
            if await git.ok("merge-base", "--is-ancestor", shared, tip):
                continue  # it does not build on the train's commits
            await git.ok("rebase", "--abort")
            await git("checkout", "-q", "-f", "--detach", head)
            if not await git.ok("rebase", "-q", "--onto", tip, squashed):
                await git.ok("rebase", "--abort")
                continue
            if await git.ok("push", "-q", f"--force-with-lease=refs/heads/{branch}:{head}", "origin", f"HEAD:refs/heads/{branch}"):
                moved.append(branch)
        await git.ok("checkout", "-q", "-f", "--detach", tip)
    return moved


async def _remove(git: Git, branches: dict[str, str], timeout: float = 600) -> None:
    """Remove landed branches from the remote. Only while a branch still points to the commit that
    landed: commits pushed to it since are not lost."""
    for branch, sha in branches.items():
        await git.ok("push", "-q", f"--force-with-lease=refs/heads/{branch}:{sha}", "origin", f":refs/heads/{branch}", timeout=timeout)


# Branches that stay whatever points at them: a repository keeps these on purpose.
KEPT_NAMES = {"main", "master", "develop", "development", "dev", "trunk", "staging", "production", "stable", "gh-pages"}
KEPT_PREFIXES = ("release", "hotfix", "dependabot/")


# How far back the base branch's history is searched for the point at which a branch had landed.
LANDED_SEARCH = 1000


def _tidy_folder(where: Path) -> Path:
    """What the tidy keeps in a clone: per head of a branch the commits of the base branch it was compared with."""
    return where / ".git" / "plainboard-tidy"


async def merged_how(git: Git, sha: str, tip: str) -> str:
    """How the content of a commit is on the base branch already, by content and not only by history:
    "ancestor" (its commits are there), "merged" (merging it into the base branch changes nothing) or
    "landed at <commit>" (at that commit of the base branch merging it changed nothing: it got there
    squashed, rebased or together with other branches, and the base branch went on since). Empty: it
    has something of its own, or that is unclear.

    What merging a commit into a commit gives never changes, so a pair that was compared is not compared
    again (``_tidy_folder``), also when the search was cut short. The merges' objects go to a folder that
    is removed: in the clone nothing would refer to them, and enough of those stop git's own clean-up."""
    if await git.ok("merge-base", "--is-ancestor", sha, tip):
        return "ancestor"
    try:
        shared = await git("merge-base", tip, sha)
    except WorkspaceError:
        return ""  # no common history
    listed = await git("log", "--first-parent", f"--max-count={LANDED_SEARCH}", "--format=%H %T", f"{shared}..{tip}")
    assert git.cwd is not None
    folder_ = _tidy_folder(git.cwd)
    seen_file, objects = folder_ / "seen" / sha, folder_ / "objects"
    seen_file.parent.mkdir(parents=True, exist_ok=True)
    seen = set(seen_file.read_text().split()) if seen_file.exists() else set()
    apart = git.writing_to(objects)
    try:
        with seen_file.open("a", buffering=1) as compared:
            for index, line in enumerate(listed.splitlines()):
                commit, _, tree = line.partition(" ")
                if commit in seen:
                    continue
                try:
                    merged = (await apart("merge-tree", "--write-tree", "--no-messages", commit, sha)).split()[0]
                except (WorkspaceError, IndexError) as exc:
                    if getattr(exc, "code", None) == 1:  # it conflicts with that state; anything else is no answer
                        compared.write(commit + "\n")
                    continue
                if merged == tree.strip():
                    return "merged" if index == 0 else f"landed at {commit[:12]}"
                compared.write(commit + "\n")
    finally:
        shutil.rmtree(objects, ignore_errors=True)
    return ""


async def _clone(credentials: Credentials, remote: RepoSpec, where: Path) -> Git:
    """git in the runner's own clone of a repository, made on first use (empty: only what is fetched)."""
    where.mkdir(parents=True, exist_ok=True)
    git = Git(credentials, remote, where)
    if not (where / ".git").exists():
        await git("init", "-q")
        await git("remote", "add", "origin", remote.url)
    else:
        await git("remote", "set-url", "origin", remote.url)
    return git


LOG_FILES = 30  # changed paths named per commit; the rest is counted
PRESENT_ONE_BY_ONE = 20  # commits asked one at a time; more: against the branch's whole history at once


async def commit_log(spec: GitLogSpec) -> GitLogResult:
    """The newest commits of the base branch (no merges), after ``spec.since`` when that is still on it
    (after a force push: the newest ones again), each with its message, changed paths and line counts.
    With ``spec.upto`` the older history instead: the commits of ``upto`` after its ``skip`` newest (when
    ``upto`` is no longer on the branch: of the head, from its newest; ``head`` says which was read)."""
    async with _lock(spec.key):
        git = await _clone(spec.credentials, spec.remote, folder(spec.key))
        base = spec.base or await default_branch(git, spec.remote.url)
        await git("fetch", "-q", "--no-tags", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
        head = (await git("rev-parse", f"refs/remotes/origin/{base}")).strip()
        total = int((await git("rev-list", "--count", "--no-merges", head)).strip() or 0)
        skip = 0
        if spec.upto and (spec.upto == head or await git.ok("merge-base", "--is-ancestor", spec.upto, head)):
            head, skip = spec.upto, spec.skip  # the older history, page by page from a fixed commit
        result = GitLogResult(branch=base, head=head, total=total)
        if spec.since and spec.since == head:
            return result
        span = head
        if spec.since and await git.ok("merge-base", "--is-ancestor", spec.since, head):
            span = f"{spec.since}..{head}"
        out = await git("log", "--no-merges", f"-n{spec.limit}", f"--skip={skip}", "--format=%x1e%H%x1f%P%x1f%an%x1f%cI%x1f%B%x1f", "--numstat", "-M", span, timeout=300)
        mainline = set((await git("rev-list", "--first-parent", head, timeout=120)).split())  # made on the branch, not merged into it
        for record in (r for r in out.split("\x1e") if r.strip()):  # the output comes stripped, and \x1e counts as a space
            sha, parents, author, date, message, stats = (record.split("\x1f", 5) + [""] * 6)[:6]
            sha = sha.strip()
            commit = GitCommit(sha=sha, author=author, date=date, message=message.strip(), parents=parents.split(), mainline=sha in mainline)
            for line in stats.strip().splitlines():
                added, _, rest = line.partition("\t")
                deleted, _, path = rest.partition("\t")
                if not path:
                    continue
                commit.file_count += 1
                commit.insertions += int(added) if added.isdigit() else 0
                commit.deletions += int(deleted) if deleted.isdigit() else 0
                moved = renamed(path)
                if moved:
                    commit.renames[moved[0]] = moved[1]
                for name in moved or (path,):
                    if len(commit.files) < LOG_FILES:
                        commit.files.append(name)
            result.commits.append(commit)
        for commit in result.commits[: spec.diffs]:
            commit.diff = await _diff(git, commit.sha, spec.diff_chars) if spec.diff_chars else ""
        return result


# Lock files and the like: version bumps of dependencies, never what docs describe (and the bulk of many diffs).
DIFF_EXCLUDE = ("*.lock", "*-lock.json", "*-lock.yaml", "*.lock.json", "go.sum", "*.min.js", "*.min.css", "*.svg", "*.snap")


async def _diff(git: Git, span: str, chars: int) -> str:
    """The changed lines of ``span`` (a commit, or "a..b"), without context, cut at ``chars``."""
    args = ["diff" if ".." in span else "show", "--no-color", "--no-ext-diff", "-U0", "-M", "--diff-filter=ACDMR", *(() if ".." in span else ("--format=",))]
    try:
        out = await git(*args, span, "--", ".", *[f":(exclude,glob)**/{p}" for p in DIFF_EXCLUDE], timeout=120)
    except WorkspaceError:
        return ""  # a span git can't read: no lines
    return out[:chars]


async def tags(spec: GitTagsSpec) -> GitTagsResult:
    """The repository's tags, newest first; each new one (not in ``spec.known``, when that is not empty) with the
    commit subjects and changed lines since the tag before it."""
    async with _lock(spec.key):
        git = await _clone(spec.credentials, spec.remote, folder(spec.key))
        await git("fetch", "-q", "--force", "--prune", "origin", "+refs/tags/*:refs/tags/*", timeout=300)
        fmt = "%(refname:strip=2)%1f%(*objectname)%1f%(objectname)%1f%(creatordate:iso-strict)%1f%(contents:subject)"
        out = await git("for-each-ref", "--sort=-v:refname", "--sort=-creatordate", f"--count={spec.limit + 1}", f"--format={fmt}", "refs/tags")
        result = GitTagsResult()
        for line in out.splitlines():
            name, peeled, sha, date, subject = (line.split("\x1f") + [""] * 5)[:5]
            if name:
                result.tags.append(GitTag(name=name, sha=peeled or sha, date=date, subject=subject.strip()))
        known = set(spec.known)
        new = [i for i, t in enumerate(result.tags) if known and t.name not in known and i + 1 < len(result.tags)]
        for i in new[: spec.diffs]:
            tag, before = result.tags[i], result.tags[i + 1]
            tag.previous = before.name
            span = f"{before.sha}..{tag.sha}"
            tag.subjects = [line.strip() for line in (await git("log", "--no-merges", "-n100", "--format=%s", span)).splitlines() if line.strip()]
            tag.diff = await _diff(git, span, spec.diff_chars) if spec.diff_chars else ""
        result.tags = result.tags[: spec.limit]
        return result


def renamed(path: str) -> tuple[str, str] | None:
    """A rename as ``--numstat`` names it ("old => new", "dir/{old => new}/file"): (old, new); else None."""
    if " => " not in path:
        return None
    if (start := path.find("{")) >= 0 and (end := path.find("}", start)) > start and " => " in path[start:end]:
        old, new = path[start + 1 : end].split(" => ", 1)
        both = (path[:start] + old + path[end + 1 :], path[:start] + new + path[end + 1 :])
        return both[0].replace("//", "/").strip("/"), both[1].replace("//", "/").strip("/")
    old, new = path.split(" => ", 1)
    return old, new


def matches(path: str, patterns: list[str]) -> bool:
    """A path under a prefix or matching a glob (the app's ``docs_watcher.matches``)."""
    for pattern in patterns:
        pattern = pattern.strip().lstrip("./")
        if not pattern:
            continue
        if any(ch in pattern for ch in "*?["):
            if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, pattern.rstrip("/") + "/*"):
                return True
        elif path == pattern or path.startswith(pattern.rstrip("/") + "/"):
            return True
    return False


async def present(spec: GitPresentSpec) -> GitPresentResult:
    """Which commits are on the base branch and which paths are gone at its tip, as last fetched (``commit_log``)."""
    where = folder(spec.key)
    if not (where / ".git").exists():
        raise WorkspaceError("The repository was not read here yet")
    tip = f"refs/remotes/origin/{spec.base}"

    async def git(*args: str) -> str:
        return await run_cmd(["git", *args], cwd=where, env={}, timeout=60)

    result = GitPresentResult()
    if len(spec.shas) > PRESENT_ONE_BY_ONE:  # many (the index's sweep, full shas): the branch's history once
        history = set((await git("rev-list", tip)).split())
        result.on_base = [sha for sha in spec.shas if sha in history]
    for sha in spec.shas if len(spec.shas) <= PRESENT_ONE_BY_ONE else []:
        try:
            await git("merge-base", "--is-ancestor", sha, tip)
            result.on_base.append(sha)
        except WorkspaceError:
            pass
    if spec.paths:
        there = set((await git("ls-tree", "-r", "--name-only", tip, "--", *spec.paths)).splitlines())
        result.missing = [p for p in spec.paths if p not in there]
    if spec.patterns:
        files = (await git("ls-tree", "-r", "--name-only", tip)).splitlines()
        there = set(files) | {f[:i] for f in files for i in range(len(f)) if f[i] == "/"}  # the files and their folders
        result.unmatched = [
            p for p in spec.patterns
            if (p.strip().lstrip("./").rstrip("/") not in there if not any(ch in p for ch in "*?[") else not any(matches(f, [p]) for f in files))
        ]  # fmt: skip
    return result


# A tidy ends by itself before the app gives up on it (600 s): this long it looks for branches, then so long it
# removes what it found (plus one push and one look at the remote). What is left is for the next one.
TIDY_SECONDS = 240
TIDY_REMOVE_SECONDS = 120
TIDY_REFS = "refs/tidy/"  # its own copies of the remote's branches: a train fetches into refs/remotes/origin meanwhile


async def tidy(spec: TidySpec) -> TidyResult:
    """Remove the branches whose content is all on the base branch already: what merging left behind,
    also squashed, rebased or inside another branch (``merged_how``). Only a name goes, never work: a
    branch stays if anything of it is not proven to be on the base branch, if its last commit is young
    (a branch just started or pushed), if it is the base or the default branch, has a name repositories
    keep on purpose, is named in ``spec.keep``, or, on GitHub, is protected or part of an open pull
    request. Branches with work of their own whose last commit is older than ``spec.stale_days`` are
    named in the result, and stay.

    Trains go first: the clone's lock is held only to set the clone up and for each single removal."""
    started = asyncio.get_running_loop().time()
    alone = _lock(f"{spec.key}:tidy")  # one tidy of a clone at a time; no key of a clone has a colon
    try:
        async with asyncio.timeout_at(started + TIDY_SECONDS):
            await alone.acquire()
    except TimeoutError:
        raise WorkspaceError("An earlier tidy of this repository is still running") from None
    try:
        return await _tidy(spec, started + TIDY_SECONDS)
    finally:
        alone.release()
        if piled_up(spec.key):
            task = asyncio.create_task(clear_loose(spec.key))
            _background.add(task)
            task.add_done_callback(_background.discard)


async def _tidy(spec: TidySpec, until: float) -> TidyResult:
    where = folder(spec.key)
    url = spec.remote.url
    lock = _lock(spec.key)
    gone: dict[str, TidyBranch] = {}
    result = TidyResult()
    searching = False
    try:
        async with asyncio.timeout_at(until):
            async with lock:
                git = await _clone(spec.credentials, spec.remote, where)
            heads = await remote_heads(git, url)
            try:
                default = await default_branch(git, url)
            except WorkspaceError:
                default = ""  # a remote whose HEAD names no branch
            base = spec.base or default
            if base not in heads:
                raise WorkspaceError(f"Base branch {base or '?'} not found on the remote")
            keep = {base, default, *spec.keep, *KEPT_NAMES}  # whatever git says about them
            if spec.github:
                # A branch an open pull request comes from or is based on: the host would close it with the
                # branch. And a protected one. If this cannot be read, nothing is removed.
                listed = await run_cmd(
                    ["gh", "api", "--paginate", f"repos/{spec.github}/pulls?state=open&per_page=100", "--jq", ".[] | .base.ref, .head.ref"], cwd=None, env=git.env, timeout=120
                )
                protected = await run_cmd(
                    ["gh", "api", "--paginate", f"repos/{spec.github}/branches?protected=true&per_page=100", "--jq", ".[].name"], cwd=None, env=git.env, timeout=120
                )
                keep |= {line.strip() for line in (listed + "\n" + protected).splitlines() if line.strip()}
            candidates = {name: sha for name, sha in sorted(heads.items()) if name not in keep and not name.startswith(KEPT_PREFIXES)}
            await _forget_gone(git, {base, *candidates}, set(heads.values()))
            await git("fetch", "-q", "--no-tags", "--no-write-fetch-head", url, *(f"+refs/heads/{name}:{TIDY_REFS}{name}" for name in (base, *candidates)))
            tip = await git("rev-parse", f"{TIDY_REFS}{base}")
            now = time.time()
            young = now - spec.min_age_hours * 3600
            stale = now - spec.stale_days * 86400
            searching = True
            for name, sha in candidates.items():
                when = int(await git("show", "-s", "--format=%ct", sha))
                if when > young or len(gone) >= spec.limit:
                    continue
                if how := await merged_how(git, sha, tip):
                    gone[name] = TidyBranch(name=name, sha=sha, how=how)
                elif when < stale:
                    result.unmerged.append(TidyBranch(name=name, sha=sha, days=int((now - when) // 86400)))
    except TimeoutError:
        if not searching:
            raise WorkspaceError(f"The branches could not be read within {TIDY_SECONDS} s") from None
        result.complete = False
    for name, branch in gone.items():
        try:
            async with asyncio.timeout_at(until + TIDY_REMOVE_SECONDS):
                await lock.acquire()
        except TimeoutError:
            break
        try:
            await _remove(git, {name: branch.sha}, timeout=60)
        finally:
            lock.release()
    left = await remote_heads(git, url) if gone else {}
    result.removed = [b for name, b in gone.items() if name not in left]
    result.deleted = [b.name for b in result.removed]
    return result


async def _forget_gone(git: Git, names: set[str], heads: set[str]) -> None:
    """Drop what the tidy keeps in the clone for branches that are gone from the remote or have moved."""
    assert git.cwd is not None
    for ref in (await git("for-each-ref", "--format=%(refname)", TIDY_REFS)).splitlines():
        if ref.removeprefix(TIDY_REFS) not in names:
            await git("update-ref", "-d", ref)
    shutil.rmtree(_tidy_folder(git.cwd) / "objects", ignore_errors=True)  # of one that was killed
    for file in (_tidy_folder(git.cwd) / "seen").glob("*"):
        if file.name not in heads:
            file.unlink(missing_ok=True)


LOOSE_OBJECTS = 6700  # git's own limit (gc.auto): with more that nothing refers to, its clean-up gives up
CLEAR_EVERY = 6 * 3600
_background: set[asyncio.Task[None]] = set()
_cleared: dict[str, float] = {}  # clone -> when its loose objects were last cleared


def piled_up(key: str) -> bool:
    """Whether a clone has too many loose objects, estimated as git does it: from one of their 256 folders."""
    if time.time() - _cleared.get(key, 0) < CLEAR_EVERY:
        return False
    try:
        return sum(1 for _ in (folder(key) / ".git" / "objects" / "17").iterdir()) * 256 > LOOSE_OBJECTS
    except OSError:
        return False


async def clear_loose(key: str) -> None:
    """Remove the objects nothing refers to from a clone that has piled up too many, so that git's own clean-up
    (``gc --auto``) works again. Only those older than a day: what a running train or check has made stays, and what
    HEAD, a branch or the index leads to anyway. It gives way as soon as anybody wants the clone, and goes on
    another time."""
    where, lock = folder(key), _lock(key)
    if lock.locked():
        return
    try:
        async with lock:
            work = asyncio.create_task(run_cmd(["git", "prune", "--expire=1.day.ago"], cwd=where, env={}, timeout=1800))
            try:
                while not work.done():
                    if lock.wanted:
                        return
                    await asyncio.wait({work}, timeout=0.2)
                await work
            finally:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            (where / ".git" / "gc.log").unlink(missing_ok=True)  # git waits a day after it gave up
            _cleared[key] = time.time()
    except (WorkspaceError, OSError) as exc:
        log.warning("The loose objects of %s were not cleared: %s", key, exc)


def merge_message(subjects: list[str]) -> str:
    """What PlainBoard's merge commits (and the pull requests whose merge may write one) are called: what the
    branches change, by their head commits' subjects. Never the branch names: they can name tickets and agents."""
    subjects = [s for s in subjects if s]
    if len(subjects) == 1:
        return f"Merge: {subjects[0]}"[:250]
    return f"Merge {len(subjects)} changes" if subjects else "Merge changes"


async def _subjects(git: Git, refs: list[str]) -> list[str]:
    out = []
    for ref in refs:
        try:
            out.append((await git("log", "-1", "--format=%s", ref)).strip())
        except WorkspaceError:
            out.append("")
    return out


async def subjects(credentials: Credentials, remote: RepoSpec, key: str, shas: list[str]) -> list[str]:
    """The subjects of these commits in the clone ("" for one it does not have)."""
    where = folder(key)
    if not (where / ".git").exists():
        return ["" for _ in shas]
    return await _subjects(Git(credentials, remote, where), shas)


async def delete_branches(credentials: Credentials, remote: RepoSpec, key: str, branches: dict[str, str]) -> None:
    where = folder(key)
    if (where / ".git").exists():
        await _remove(Git(credentials, remote, where), branches)
