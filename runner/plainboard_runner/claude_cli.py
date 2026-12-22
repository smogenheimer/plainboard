"""Claude Code keeps itself current like the Codex CLI (codex_cli.py): only a newer Claude Code lists and knows new
Claude models, and the one bundled with claude-agent-sdk changes only with a new image. Now and then the runner asks
npm for the newest version, installs it next to the others in its home (``ROOT/<version>``) and tries it: it must
start and list models, without a sign-in. Only then do new runs use it (``binary``); running ones keep theirs. A
version that fails its try is not tried again; one that can't be installed changes nothing. Once the image bundles
a version as new, the bundled one is used again.

``PLAINBOARD_CLAUDE_BIN`` (a Claude Code of one's own, for signing in) or ``PLAINBOARD_CLAUDE_UPDATE=0`` turn this off."""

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

PACKAGE = "@anthropic-ai/claude-code"
ROOT = Path.home() / ".plainboard" / "claude-cli"
KEEP = 2
CHECK_SECONDS = 6 * 3600
FIRST_CHECK_SECONDS = 150


def enabled() -> bool:
    return not os.environ.get("PLAINBOARD_CLAUDE_BIN") and os.environ.get("PLAINBOARD_CLAUDE_UPDATE", "1") != "0"


def bundled_version() -> str:
    """The version of the Claude Code that claude-agent-sdk brings along ("" if it does not say)."""
    try:
        from claude_agent_sdk._cli_version import __cli_version__
    except ImportError:
        return ""
    return str(__cli_version__)


def _bin(root: Path, version: str) -> Path:
    return root / version / "node_modules" / ".bin" / "claude"


def _current(root: Path) -> str | None:
    try:
        version = (root / "current").read_text().strip()
    except OSError:
        return None
    return version if version_of(version) and _bin(root, version).exists() else None


def binary(root: Path | None = None) -> str | None:
    """The Claude Code a new run starts (``cli_path``); None: the one claude-agent-sdk brings along."""
    if not enabled():
        return None
    root = root or ROOT
    version = _current(root)
    bundled = version_of(bundled_version())
    if version and (bundled is None or version_of(version) > bundled):
        return str(_bin(root, version))
    return None


async def latest() -> str:
    return await npm_latest(PACKAGE)


async def install(version: str, root: Path) -> Path:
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
    from .providers.claude_code import server_models

    if not any(str(m.get("resolvedModel") or m.get("value") or "").startswith("claude-") for m in await server_models(str(bin_))):
        raise RuntimeError("it lists no Claude models")


def prune(root: Path, keep: int = KEEP) -> None:
    if not root.is_dir():
        return
    current = _current(root)
    versions = sorted((p for p in root.iterdir() if p.is_dir() and version_of(p.name) and p.name != current), key=lambda p: version_of(p.name), reverse=True)
    for path in versions[keep - 1 if current else keep :]:
        shutil.rmtree(path, ignore_errors=True)
    for path in root.glob(".*-*"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)


async def update(root: Path | None = None, check: Callable[[Path], Awaitable[None]] = try_out) -> str | None:
    """Install and switch to a newer Claude Code if there is one. Returns the version switched to, None if none."""
    if not enabled():
        return None
    root = root or ROOT
    newest = await latest()
    have = max((v for v in (version_of(bundled_version()), version_of(_current(root) or "")) if v), default=None)
    if version_of(newest) is None or (have and version_of(newest) <= have):
        return None
    if (root / "failed").is_file() and (root / "failed").read_text().strip() == newest:
        return None
    bin_ = await install(newest, root)
    try:
        await check(bin_)
    except Exception as exc:
        log.warning("Claude Code %s failed its try, staying with the one in use: %s", newest, str(exc)[:300])
        (root / "failed").write_text(newest)
        shutil.rmtree(root / newest, ignore_errors=True)
        return None
    (root / "current").write_text(newest)
    prune(root)
    log.info("Claude Code %s is used for new runs from now on", newest)
    return newest


async def keep_current() -> None:
    """Look for a newer Claude Code shortly after the start and every few hours."""
    await asyncio.sleep(FIRST_CHECK_SECONDS)
    while enabled():
        try:
            await update()
        except Exception as exc:  # npm away, no network, a full disk: the Claude Code in use stays
            log.info("No newer Claude Code now: %s", str(exc)[:300])
        await asyncio.sleep(CHECK_SECONDS)
