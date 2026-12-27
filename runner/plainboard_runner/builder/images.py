"""The image a project's builds run in: PlainBoard's own or the project's, plus what its setup script
installs. Prepared once per project and kept until the image, the script or the builder's own image changes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from dataclasses import dataclass
from pathlib import Path

from plainboard_protocol.builds import BuildEnvironment

from . import config
from .docker import DockerError

REPO = "plainboard-build"
SETUP_SECONDS = 1800

# As the builds' user where PlainBoard's image has sudo for it, as root in a project's own image. What the
# script puts into the home is the builds' user's in both.
SETUP = r"""
exec </dev/null >>/plainboard/output 2>&1
mkdir -p "$HOME" && cd "$HOME" || exit 1
shell=sh; command -v bash >/dev/null 2>&1 && shell=bash
if ! command -v sudo >/dev/null 2>&1; then
  mkdir -p /usr/local/bin
  printf '%s\n' '#!/bin/sh' 'while [ "${1#-}" != "$1" ]; do shift; done' 'exec "$@"' > /usr/local/bin/sudo && chmod 755 /usr/local/bin/sudo && added=1
fi
"$shell" -e -c "$1"
code=$?
[ -z "$added" ] || rm -f /usr/local/bin/sudo
[ "$(id -u)" != 0 ] || chown -R 1000:1000 "$HOME"
echo "$code" >/plainboard/exit
exit "$code"
"""


class SetupFailed(Exception):
    """The image or the setup script does not work on this server. ``output``: what the script said."""

    def __init__(self, message: str, output: bytes = b"") -> None:
        super().__init__(message)
        self.output = output


@dataclass
class Ended:
    code: int
    killed: bool  # not by its own command: no exit code was written
    out_of_memory: bool


class Images:
    def __init__(self, engine) -> None:
        self.engine = engine
        self._preparing: dict[str, asyncio.Task[str]] = {}

    def tag(self, project: int, environment: BuildEnvironment) -> str:
        key = json.dumps([environment.image, environment.setup_script, self.engine.own_image])
        return f"{REPO}:p{project}-{hashlib.sha256(key.encode()).hexdigest()[:24]}"

    async def ensure(self, project: int, environment: BuildEnvironment, memory_mb: int, tell) -> str:
        """The image's name, prepared if need be (``tell``: what is going on). Builds that need the same wait for one preparation."""
        if not environment.image and not environment.setup_script.strip():
            return self.engine.own_image
        tag = self.tag(project, environment)
        if (task := self._preparing.get(tag)) is None:
            if await self.engine.docker.image(tag) is not None:
                return tag
            if (task := self._preparing.get(tag)) is None:
                tell("Preparing the project's image (setup script)")
                task = self._preparing[tag] = self.engine._spawn(self._prepare(project, environment, tag, memory_mb))
                task.add_done_callback(lambda done: (self._preparing.pop(tag, None), done.cancelled() or done.exception()))
        else:
            tell("Waits for the project's image, which is being prepared")
        return await asyncio.shield(task)  # a stopped build does not stop it: the next one needs it as well

    async def _prepare(self, project: int, environment: BuildEnvironment, tag: str, memory_mb: int) -> str:
        docker, base = self.engine.docker, environment.image or self.engine.own_image
        found = await docker.image(base)
        pulled = ""
        if found is None:
            try:
                pulled = await self.engine.pull(base)
            except DockerError as exc:
                if exc.status in (400, 401, 403, 404) or any(s in str(exc).lower() for s in ("not found", "denied", "no matching manifest", "unauthorized", "invalid reference")):
                    raise SetupFailed(f"The image {base} can't be pulled: {exc}") from exc
                raise
            found = await docker.image(base)
        try:
            return await self._set_up(project, environment, tag, memory_mb, base, found, bool(pulled))
        finally:
            self.engine.space.end(pulled)  # counted with the prepared image now

    async def _set_up(self, project: int, environment: BuildEnvironment, tag: str, memory_mb: int, base: str, found: dict | None, pulled: bool) -> str:
        docker, space = self.engine.docker, self.engine.space
        labels = ((found or {}).get("Config") or {}).get("Labels") or {}
        if environment.image and "plainboard.builder" in labels:
            raise SetupFailed(f"The image {base} was prepared for a project and can't be used by name")
        folder = config.ROOT / "builds" / f"setup-{secrets.token_hex(6)}"
        spec = self.engine.container(
            project,
            "setup",
            base,
            ["/bin/sh", "-c", SETUP, "setup", environment.setup_script or ":"],
            await asyncio.to_thread(self.engine.log_files, folder),
            memory_mb=memory_mb,
            network=True,
        )
        spec["User"] = "0:0" if environment.image else f"{config.BUILD_UID}:{config.BUILD_UID}"
        spec["Labels"] |= {"plainboard.base": base, "plainboard.pulled": "1" if pulled else ""}
        # Its own container's root, as in the runner: it installs packages. Still not privileged.
        del spec["HostConfig"]["CapDrop"], spec["HostConfig"]["SecurityOpt"]
        try:
            container, ended = await self.engine.run_to_end(project, spec, folder, SETUP_SECONDS, [])
            try:
                if ended is None:
                    raise SetupFailed(f"The setup script did not end within {SETUP_SECONDS // 60} minutes", _end_of(folder))
                if ended.killed and not ended.out_of_memory:
                    raise DockerError(0, "The setup script's container was ended from outside")
                if ended.out_of_memory and ended.code:
                    raise MemoryError("The setup script ran out of memory")
                if ended.code:
                    raise SetupFailed(f"The setup script failed (exit code {ended.code})", _end_of(folder))
                with space.adding():
                    await docker.commit(container, *tag.split(":"))
                    space.used(f"image:{tag}")
                    await space.measure_images()
            finally:
                await docker.remove(container)
        finally:
            await space.discard(folder)
        return tag


def _end_of(folder: Path) -> bytes:
    with (folder / "output").open("rb") as fh:
        fh.seek(max(0, fh.seek(0, 2) - 64 * 1024))
        return fh.read()
