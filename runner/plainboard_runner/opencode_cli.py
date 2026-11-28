"""The OpenCode CLI keeps itself current like the Codex and Gemini CLIs (codex_cli.py, gemini_cli.py):
new OpenCode Go models and ACP features often need a newer CLI than the image has. Now and then the
runner asks npm for the newest ``@opencode/cli`` version, installs it next to the others in its home
(``ROOT/<version>``) and tries it: ``opencode acp`` must start and answer ``initialize``. Only then do
new runs use it (``binary``). A version that fails its try is not tried again; one that can't be
installed changes nothing. At most ``KEEP`` versions stay in the home.

``PLAINBOARD_OPENCODE_BIN`` names a CLI of one's own and turns this off, as does ``PLAINBOARD_OPENCODE_UPDATE=0``."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

from .codex_cli import COMMAND_TIMEOUT, _run, npm_latest, version_of

log = logging.getLogger(__name__)

PACKAGE = "@opencode/cli"
IMAGE_BIN = "opencode"
ROOT = Path.home() / ".plainboard" / "opencode-cli"
KEEP = 2
CHECK_SECONDS = 6 * 3600
FIRST_CHECK_SECONDS = 240


def own_bin() -> str | None:
    configured = os.environ.get("PLAINBOARD_OPENCODE_BIN", "").strip()
    return os.path.expanduser(configured) if configured else None


def enabled() -> bool:
    return own_bin() is None and os.environ.get("PLAINBOARD_OPENCODE_UPDATE", "1") != "0"


def _bin(root: Path, version: str) -> Path:
    return root / version / "node_modules" / ".bin" / "opencode"


def _current(root: Path) -> str | None:
    try:
        version = (root / "current").read_text().strip()
    except OSError:
        return None
    return version if version_of(version) and _bin(root, version).exists() else None


def binary(root: Path = ROOT) -> str:
    """The CLI a new OpenCode ACP server starts with."""
    if mine := own_bin():
        return mine
    version = _current(root)
    return str(_bin(root, version)) if version else IMAGE_BIN


async def latest() -> str:
    return await npm_latest(PACKAGE)


async def installed(bin_: str) -> str:
    return await _run(bin_, "--version", timeout=60)


async def install(version: str, root: Path = ROOT) -> Path:
    """``version`` into ``root/<version>``, through a folder of its own so a broken install leaves nothing behind."""
    root.mkdir(parents=True, exist_ok=True)
    if _bin(root, version).exists():
        return _bin(root, version)
    work = Path(tempfile.mkdtemp(prefix=f".{version}-", dir=root))
    try:
        await _run(
            "npm", "install", "--prefix", str(work / "pkg"), "--no-audit", "--no-fund", "--no-update-notifier", "--no-save", "--cache", str(work / "cache"), f"{PACKAGE}@{version}",
            timeout=COMMAND_TIMEOUT,
        )  # fmt: skip
        shutil.rmtree(root / version, ignore_errors=True)
        (work / "pkg").rename(root / version)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return _bin(root, version)


async def try_out(bin_: Path) -> None:
    """``opencode acp`` of the new CLI starts and answers ``initialize`` in a private temp home (no API key needed)."""
    from plainboard_protocol import Credentials

    from .providers.opencode_go import AcpServer

    with tempfile.TemporaryDirectory(prefix="plainboard-opencode-try-") as tmp:
        tmp_path = Path(tmp)
        async with AcpServer(
            Credentials(opencode_auth_mode="go_key", opencode_api_key=""),
            config_dir=tmp_path / "config",
            data_home=tmp_path / "data",
            state_home=tmp_path / "state",
            cwd=tmp_path,
            binary=str(bin_),
            require_api_key=False,
        ) as server:
            if not server.init_result:
                raise RuntimeError("opencode acp gave no initialize response")


def prune(root: Path = ROOT, keep: int = KEEP) -> None:
    """Leave the version in use and the newest others, ``keep`` in all; leftovers of broken installs go too."""
    if not root.is_dir():
        return
    current = _current(root)
    versions = sorted(
        (p for p in root.iterdir() if p.is_dir() and version_of(p.name) and p.name != current),
        key=lambda p: version_of(p.name),
        reverse=True,
    )
    for path in versions[keep - 1 if current else keep :]:
        shutil.rmtree(path, ignore_errors=True)
    for path in root.glob(".*-*"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)


async def update(root: Path = ROOT, check: Callable[[Path], Awaitable[None]] = try_out) -> str | None:
    """Install and switch to a newer CLI if there is one. Returns the version switched to, None if none."""
    if not enabled():
        return None
    newest = await latest()
    current = _current(root)
    try:
        have = version_of(await installed(binary(root)))
    except (OSError, RuntimeError):
        # Preserve an already-selected managed release on transient --version failures, while still
        # installing when no managed CLI exists and the image CLI is missing or unusable.
        have = version_of(current) if current else None
    if version_of(newest) is None or (have and version_of(newest) <= have):
        return None
    if (root / "failed").is_file() and (root / "failed").read_text().strip() == newest:
        return None  # tried already
    bin_ = await install(newest, root)
    try:
        await check(bin_)
    except Exception as exc:
        log.warning("OpenCode CLI %s failed its try, staying with the one in use: %s", newest, str(exc)[:300])
        if newest != current:
            (root / "failed").write_text(newest)
            shutil.rmtree(root / newest, ignore_errors=True)
        return None
    (root / "current").write_text(newest)
    prune(root)
    log.info("OpenCode CLI %s is used for new runs from now on", newest)
    return newest


async def keep_current() -> None:
    """Look for a newer CLI shortly after the start and every few hours."""
    await asyncio.sleep(FIRST_CHECK_SECONDS)
    while enabled():
        try:
            await update()
        except Exception as exc:  # npm away, no network, a full disk: the CLI in use stays
            log.info("No newer OpenCode CLI now: %s", str(exc)[:300])
        await asyncio.sleep(CHECK_SECONDS)
