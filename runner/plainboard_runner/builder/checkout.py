"""Brings the folder of a build to a commit. The builder runs this text in a container of its own, as the
builds' user, without network and with nothing mounted but the project's own folders: whatever names,
links and attributes the received code has, nothing outside of them can be written.

``git`` works with a state folder the builds never see. Only files that differ are written, files git
ignores stay (warm incremental builds). The build finds a ``.git`` made anew each time, with the history,
branches and tags of the clone it comes from but no hooks and no sign-in. Submodules lie in it with a
``.git`` of their own. Only Python's standard library: it runs with the image's Python."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys

OPTIONS = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "checkout.workers=0", "-c", "advice.detachedHead=false", "-c", "gc.auto=0"]


def remove(path):
    """Everything at ``path``, folders without permissions too. A link goes, never what it points at."""
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
        return
    os.chmod(path, 0o700)
    for folder, folders, _files in os.walk(path):
        for name in folders:
            inner = os.path.join(folder, name)
            if not os.path.islink(inner):
                os.chmod(inner, 0o700)
    shutil.rmtree(path)


def kept(tree):
    """Folders at the top their tool marked as its cache (cargo's target): they stay even if git does not ignore them."""
    found = []
    for entry in os.scandir(tree):
        if entry.is_dir(follow_symlinks=False) and os.path.isfile(os.path.join(entry.path, "CACHEDIR.TAG")):
            found.append(entry.name)
    return [f"--exclude=/{name}" for name in found if not set(name) & set("*?[\\!\n ")]


def folder(tree, path):
    """The folder at ``path``, made if it is not there. A link a build put on the way goes."""
    at = tree
    for part in path.split("/"):
        at = os.path.join(at, part)
        if os.path.islink(at) or not os.path.isdir(at):
            remove(at)
            os.mkdir(at)
    return at


class Repository:
    """One working folder with the state git keeps of it: a source, or a submodule in it."""

    def __init__(self, tree, state, objects, code):
        self.tree, self.state, self.objects = tree, state, objects
        self.commit = code["commit"]
        self.branch, self.refs, self.origin = code.get("branch") or "", dict(code.get("refs") or {}), code.get("origin") or ""
        self.kind = "sha256" if len(self.commit) == 64 else "sha1"

    def git(self, *args, where=None, read=False):
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": self.state,
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_DIR": where or self.state,
            "GIT_WORK_TREE": self.tree,
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": self.objects,
            "GIT_TERMINAL_PROMPT": "0",
        }
        return subprocess.run(["git", *OPTIONS, *args], cwd=self.tree, env=env, check=not read, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if read else None).stdout

    def bring(self):
        if not os.path.exists(os.path.join(self.state, "HEAD")):
            self.git("init", "-q", f"--object-format={self.kind}")
        for name in ("index.lock", "HEAD.lock"):  # of a checkout that was cut off
            remove(os.path.join(self.state, name))
        self.git("reset", "-q", "--hard", self.commit)
        self.git("clean", "-ffdq", *kept(self.tree))

    def bring_or_begin_anew(self):
        remove(os.path.join(self.tree, ".git"))
        try:
            self.bring()
        except (subprocess.CalledProcessError, OSError) as exc:
            print(f"Starting with an empty folder: {exc}", flush=True)
            for place in (self.tree, self.state):
                empty(place)
            self.bring()

    def links(self):
        """The paths of the submodules the commit records."""
        entries = self.git("ls-files", "-s", "-z", read=True).split(b"\0")
        return [os.fsdecode(entry.partition(b"\t")[2]) for entry in entries if entry.startswith(b"160000 ")]

    def write(self, submodules):
        """The ``.git`` the build finds. ``submodules``: the paths of those that are checked out, and their addresses."""
        own = os.path.join(self.tree, ".git")
        os.makedirs(os.path.join(own, "objects", "info"))
        os.makedirs(os.path.join(own, "refs", "heads"))
        config = "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        if self.kind == "sha256":
            config = "[core]\n\trepositoryformatversion = 1\n\tbare = false\n[extensions]\n\tobjectformat = sha256\n"
        if self.branch:
            self.refs[f"refs/heads/{self.branch}"] = self.commit
        pointers = {name: to[5:] for name, to in self.refs.items() if to.startswith("ref: ")}
        # Other readers than git's own insist on the first line. Not "peeled": what tags point at is not written here.
        names = sorted(self.refs.keys() - pointers.keys(), key=os.fsencode)
        packed = "# pack-refs with: sorted \n" + "".join(f"{self.refs[name]} {name}\n" for name in names)
        head = f"ref: refs/heads/{self.branch}" if self.branch else self.commit
        for name, text in (("HEAD", head), ("config", config), ("objects/info/alternates", self.objects), ("packed-refs", packed)):
            with open(os.path.join(own, name), "w") as fh:
                fh.write(text if text.endswith("\n") or not text else text + "\n")
        for name, to in pointers.items():
            self.git("symbolic-ref", name, to, where=own)
        if self.origin:
            self.git("config", "remote.origin.url", self.origin, where=own)
            self.git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", where=own)
        if submodules:
            named = self.git("config", "--blob", f"{self.commit}:.gitmodules", "-z", "--get-regexp", r"^submodule\..*\.path$", read=True)
            for entry in named.split(b"\0"):
                key, _, path = os.fsdecode(entry).partition("\n")
                if path in submodules:
                    name = key[: -len(".path")]
                    self.git("config", f"{name}.active", "true", where=own)
                    if submodules[path]:
                        self.git("config", f"{name}.url", submodules[path], where=own)
        shutil.copy2(os.path.join(self.state, "index"), os.path.join(own, "index"))
        os.chmod(self.tree, stat.S_IMODE(os.stat(self.tree).st_mode) | 0o700)


def empty(place):
    os.chmod(place, 0o755)
    for name in os.listdir(place):
        remove(os.path.join(place, name))


def checkout(tree, state, objects, code):
    submodules = {s["path"]: s for s in code.get("submodules") or []}
    states, before = os.path.join(state, "submodules"), os.path.join(state, "submodules.json")
    if os.path.exists(before):  # their .git first: to git such a folder is not a part of the repository around it
        with open(before) as fh:
            for path in sorted(json.load(fh), key=len, reverse=True):
                if not any(os.path.islink(os.path.join(tree, *path.split("/")[: n + 1])) for n in range(path.count("/") + 1)):
                    remove(os.path.join(tree, path, ".git"))
    todo = [("", Repository(tree, state, objects, code))]
    done = []
    while todo:
        path, repository = todo.pop()
        repository.bring_or_begin_anew()
        done.append((path, repository))
        for link in repository.links():
            inner = f"{path}/{link}" if path else link
            place = folder(repository.tree, link)
            if inner in submodules:
                own = os.path.join(states, hashlib.sha256(inner.encode()).hexdigest()[:20])
                os.makedirs(own, exist_ok=True)
                todo.append((inner, Repository(place, own, objects, submodules[inner])))
            else:
                empty(place)
    here = {path for path, _ in done}
    with open(before, "w") as fh:
        json.dump(sorted(here - {""}), fh)
    used = {os.path.basename(repository.state) for path, repository in done if path}
    for name in os.listdir(states) if os.path.isdir(states) else []:
        if name not in used:
            remove(os.path.join(states, name))
    for path, repository in done:
        inside = f"{path}/" if path else ""
        repository.write({p[len(inside) :]: submodules[p].get("origin") or "" for p in here if p and p.startswith(inside)})


if __name__ == "__main__":
    for place, source in zip(json.loads(sys.argv[1]), json.load(sys.stdin), strict=True):
        checkout(**place, code=source)
