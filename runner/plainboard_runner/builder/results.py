"""Puts the files a build was asked for into one archive. Like checkout.py the builder runs this text in a
container of its own: the build's folder is there read-only and nothing else, so no name and no link of the
build's leads to anything of the server's. Only Python's standard library."""

import glob
import json
import os
import sys
import tarfile


class TooLarge(Exception):
    pass


def plain(top, path, named=0):
    """Whether no folder on the way is a link, except the first ``named``, and nothing of it is git's."""
    parts = path.split("/")
    if any(p.lower() == ".git" for p in parts):
        return False
    return not any(os.path.islink(os.path.join(top, *parts[:n])) for n in range(named + 1, len(parts)))


def spelled(pattern):
    """How many folders at its start a pattern spells out. Only these may be links: whoever wrote it meant them."""
    parts = pattern.split("/")
    return next((n for n, part in enumerate(parts) if set(part) & set("*?[")), len(parts) - 1)


def leads_out(top, pattern):
    """The first link a pattern spells out that leads out of the build's folder, or into git's."""
    parts, real = pattern.split("/"), os.path.realpath(top)
    for n in range(1, spelled(pattern) + 1):
        path = os.path.join(top, *parts[:n])
        if os.path.islink(path):
            to = os.path.relpath(os.path.realpath(path), real).split("/")
            if to[0] == ".." or any(p.lower() == ".git" for p in to):
                return "/".join(parts[:n])
    return ""


def find(top, patterns):
    """Every file and link the patterns name, folders with all that is in them; and the patterns that name nothing."""
    found, missing = set(), []
    for pattern in patterns:
        if link := leads_out(top, pattern):
            missing.append(f"{pattern} ({link} is a symbolic link that leads out of the repository on the build server: use a normal folder, or let .gitignore name {link} without a slash at the end)")
            continue
        named = spelled(pattern)
        hits = [pattern] if os.path.lexists(os.path.join(top, pattern)) else glob.glob(pattern, root_dir=top, recursive=True, include_hidden=True)
        some = False
        for hit in hits:
            hit = os.path.normpath(hit)
            path = os.path.join(top, hit)
            if hit != "." and not plain(top, hit, named):
                continue
            if os.path.isdir(path) and (hit.count("/") < named or not os.path.islink(path)):
                for folder, folders, files in os.walk(path):
                    folders[:] = [f for f in folders if f.lower() != ".git"]
                    for name in [*files, *(f for f in folders if os.path.islink(os.path.join(folder, f)))]:
                        inner = os.path.relpath(os.path.join(folder, name), top)
                        if plain(top, inner, named):
                            found.add(inner)
                            some = True
            elif os.path.lexists(path):
                found.add(hit)
                some = True
        if not some:
            missing.append(pattern)
    return sorted(found), missing


def collect(top, patterns, target, most):
    names, missing = find(top, patterns)
    said = {"missing": missing, "error": ""}
    total = 0
    try:
        with open(target, "wb") as out, tarfile.open(fileobj=out, mode="w:gz", compresslevel=1, format=tarfile.PAX_FORMAT) as tar:
            for name in names:
                path = os.path.join(top, name)
                info = tar.gettarinfo(path, arcname=name)
                if info is None or not (info.isreg() or info.issym() or info.islnk()):
                    continue
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                if info.issym():
                    tar.addfile(info)
                    continue
                info.type, info.linkname = tarfile.REGTYPE, ""  # a second name of the same file is a file of its own
                try:
                    source = open(path, "rb")
                except OSError:
                    missing.append(f"{name} (not readable)")
                    continue
                with source:
                    info.size = os.fstat(source.fileno()).st_size
                    total += info.size
                    if total > most:
                        raise TooLarge
                    tar.addfile(info, source)
    except TooLarge:
        said["error"] = f"the result files are larger than {most // 1024**2} MB together: they were not brought back"
        open(target, "wb").close()
    print(json.dumps(said), flush=True)


if __name__ == "__main__":
    collect(**json.loads(sys.argv[1]), **json.load(sys.stdin))
