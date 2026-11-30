"""OpenCode Go provider built on the OpenCode CLI's ACP server (``opencode acp``: JSON-RPC 2.0 over stdio).

Auth: an OpenCode Go subscription API key from ``opencode.ai/console`` (``Credentials.opencode_api_key``,
falling back to ``OPENCODE_API_KEY`` for installation accounts). Every run strips ambient OpenCode and
third-party provider keys so host credentials never leak into a turn, and injects the account's key via
``OPENCODE_API_KEY`` plus ``OPENCODE_AUTH_CONTENT`` (for OpenCode 1.x compatibility).

Key operational safeguards distilled from T3 Code, Orca, and OpenCode's ACP server:
- Auto-updated ``@opencode/cli`` managed by ``opencode_cli.py`` (pinned in Dockerfile, ``OPENCODE_DISABLE_AUTOUPDATE=true``
  at runtime), compatible with both OpenCode 2.x and 1.x ``opencode acp``.
- Deterministic private ``OPENCODE_CONFIG_DIR`` keyed by system prompt hash with ``AGENTS.md`` (OpenCode 2.x)
  plus ``OPENCODE_CONFIG_CONTENT.instructions`` (OpenCode 1.x) so prompt caching stays warm across turns.
- Shared ``XDG_DATA_HOME`` / ``XDG_STATE_HOME`` under ``~/.plainboard/opencode`` for agent turns so sessions
  resume cleanly across OpenCode Go accounts via ``session/resume`` (2.x) or ``session/load`` (1.x), while
  disposable completions use an isolated temporary store.
- Mid-turn steering via ``_session/steering`` when advertised (OpenCode 2.x) or follow-up prompt (1.x),
  with urgent tool interruption via ``session/cancel``.
- Accurate OpenCode token accounting (``output_tokens = outputTokens + thoughtTokens``), MCP tool
  normalization (``<server>_<tool>`` -> ``mcp__<server>__<tool>``), and non-zero shell exit detection from
  ``rawOutput.metadata.exit`` even when OpenCode reports ``status="completed"``.
- Go plan usage limits (5-hour rolling, weekly, monthly) from ``https://opencode.ai/zen/go/v1/usage`` and
  live chat model catalog from ``https://opencode.ai/zen/go/v1/models``.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.parse
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from plainboard_protocol import (
    AssistantTextEvent,
    CheckResult,
    CompactionEvent,
    CompletionResult,
    CompletionSpec,
    Credentials,
    LimitsEvent,
    LimitWindow,
    McpServerSpec,
    ModelInfo,
    ProviderInfo,
    ResultEvent,
    RunEvent,
    RunSpec,
    SessionEvent,
    TextDeltaEvent,
    ToolResultEvent,
    ToolUseEvent,
    UsageEvent,
)

from .. import notices, opencode_cli, read_only, signins
from ..config import TOOL_RESULT_PREVIEW_CHARS
from ..mcp_stdio import BRIDGE_FILE_ENV, write_bridge_file
from ..tool_bridge import ToolBridge
from ..workspace import tool_env
from .base import Provider, merge_efforts

log = logging.getLogger(__name__)

NAME = "opencode_go"
GO_PROVIDER_ID = "opencode-go"
GO_MODELS_URL = "https://opencode.ai/zen/go/v1/models"
GO_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
HTTP_USER_AGENT = "plainboard/0.1"
SHARED_HOME = Path.home() / ".plainboard" / "opencode"
BRIDGE_DIR = Path(tempfile.gettempdir()) / "plainboard-bridge"
MCP_SERVER_NAME = "plainboard"

MAX_LINE_BYTES = 64 * 1024 * 1024
REQUEST_TIMEOUT = 120
STARTUP_TIMEOUT = 120
PROMPT_INACTIVITY_TIMEOUT = 15 * 60
NOTICE_GRACE_SECONDS = 60
NOTICE_CHECK_SECONDS = 2
MAX_TURNS_CANCEL_SECONDS = 30  # how long OpenCode gets to acknowledge a max_turns session/cancel
MODELS_TTL_SECONDS = 3600
PLAN_KEEP_SECONDS = 3600
HTTP_TIMEOUT = 15
USAGE_RETRY_DELAY_SECONDS = 0.4
MAX_USAGE_PAYLOAD_CHARS = 1_000_000
MAX_ERROR_BODY_CHARS = 4_000

# Curated fallback list shown when offline or before /zen/go/v1/models is fetched.
MODELS = [
    ModelInfo(id="deepseek-v4-pro", label="DeepSeek V4 Pro", tier="xlarge"),
    ModelInfo(id="qwen4-max", label="Qwen4 Max", tier="xlarge"),
    ModelInfo(id="glm-5.3", label="GLM-5.3", tier="large"),
    ModelInfo(id="kimi-k3.1-pro", label="Kimi K3.1 Pro", tier="large"),
    ModelInfo(id="minimax-m3", label="MiniMax-M3", tier="medium"),
    ModelInfo(id="kimi-k3", label="Kimi K3", tier="medium"),
    ModelInfo(id="deepseek-v4.1-flash", label="DeepSeek V4.1 Flash", tier="small"),
    ModelInfo(id="glm-5.3-flash", label="GLM-5.3-Flash", tier="small"),
]
EFFORTS = ["minimal", "low", "medium", "high", "xhigh", "max"]

# Ambient OpenCode and third-party provider variables stripped before every launch so host credentials
# or user config overlays never leak into an isolated PlainBoard run.
REMOVED_ENV_KEYS = frozenset(
    {
        "OPENCODE_API_KEY",
        "OPENCODE_AUTH_CONTENT",
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_CONFIG_DIR",
        "OPENCODE_CONFIG",
        "OPENCODE_DB",
        "OPENCODE_PASSWORD",
        "OPENCODE_SERVER_PASSWORD",
        "OPENCODE_CLIENT",
        "OPENCODE_DISABLE_AUTOUPDATE",
        "OPENCODE_ENABLE_QUESTION_TOOL",
        "OPENCODE_DISABLE_TERMINAL_TITLE",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "BROWSER",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "ELECTRON_RUN_AS_NODE",
        "PYTHONUNBUFFERED",
    }
)
REMOVED_ENV_PREFIXES = ("ORCA_OPENCODE_", "ORCA_DATA_ACCOUNT_")

COMMAND_LINE_LIMIT = 8_000
COMMAND_TRUNCATED_SUFFIX = "\n\n[Command truncated]"
OUTPUT_TRUNCATED_PREFIX = "[Earlier output truncated]\n\n"
READ_ONLY_KINDS = frozenset({"read", "search", "think"})
INTERRUPTED = "[PlainBoard] Your running tool call was interrupted for this message, and its work may be half done."

# OpenCode error classification (Orca opencode-dialect.ts & T3 Code providerErrorMessage.ts)
QUOTA_ERROR_NAMES = frozenset(
    {
        "provider.go-limit",
        "provider.rate-limit",
        "provider.quota",
        "provider.budget-limit",
        "provider.model-budget-limit",
    }
)
NON_RESET_QUOTA_PATTERNS = (
    re.compile(r"\b(?:insufficient (?:balance|account funds)|credit limit exceeded|payment required|account invoice is overdue|billing_error)\b", re.I),
    re.compile(r"\bplease add or update your payment method to continue\b", re.I),
    re.compile(r"\b(?:GLM Coding Plan|enterprise) package has expired\b", re.I),
    re.compile(r"\byour current subscription plan does not yet include access to\b", re.I),
)
HTML_TITLE_RE = re.compile(r"<title[^>]*>([^<]*)</title>", re.I)


class OpenCodeError(RuntimeError):
    def __init__(self, message: str, *, rpc_code: int | None = None, rpc_data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.rpc_code = rpc_code
        self.rpc_data = rpc_data if isinstance(rpc_data, dict) else {}


def acp_model_id(model: str) -> str:
    """Normalize a PlainBoard OpenCode Go model ID to OpenCode's ``provider/model`` ACP selector."""
    clean = (model or "").strip()
    if not clean:
        return ""
    return clean if "/" in clean else f"{GO_PROVIDER_ID}/{clean}"


def strip_go_prefix(model_id: str) -> str:
    clean = (model_id or "").strip()
    prefix = f"{GO_PROVIDER_ID}/"
    return clean[len(prefix) :] if clean.startswith(prefix) else clean


def guess_tier(model_id: str) -> str:
    """Word-boundary tier heuristic so model switches pick an equivalent tier cleanly."""
    clean = strip_go_prefix(model_id)
    tokens = set(re.split(r"[^a-z0-9]+", clean.lower()))
    if tokens & {"flash", "mini", "nano", "lite", "haiku", "luna", "air", "fast"}:
        return "small"
    if tokens & {"max", "ultra", "opus", "neon"}:
        return "xlarge"
    if tokens & {"pro", "carbon", "code", "coder"}:
        return "large"
    return "medium"


def parse_timestamp(value: Any) -> int | None:
    """Parse an ISO-8601 string or numeric unix timestamp (seconds or milliseconds) into unix seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None
        return int(value / 1000) if value > 1e12 else int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            ts = int(dt.timestamp())
            return ts if ts > 0 else None
        except ValueError:
            return None
    return None


def readable_error_message(message: str | None, status: int | None = None, body: str | None = None) -> str:
    """Replace OpenCode's ``<none>`` placeholder with an HTTP title/status description when available."""
    text = (message or "").strip()
    if text and text.lower() != "<none>":
        return text
    if body:
        if m := HTML_TITLE_RE.search(body):
            title = re.sub(r"\s+", " ", m.group(1)).strip()
            if title:
                return f"{title} (HTTP {status})." if isinstance(status, int) else title
    if isinstance(status, int):
        return f"OpenCode Go failed the request (HTTP {status})."
    return "OpenCode Go failed the request and did not include an error message."


def parse_go_models_payload(payload: Any) -> list[ModelInfo]:
    """Parse ``GET https://opencode.ai/zen/go/v1/models`` into PlainBoard ``ModelInfo`` entries."""
    if not isinstance(payload, dict):
        return []
    raw_data = payload.get("data")
    if not isinstance(raw_data, list):
        return []
    known = {m.id: m for m in MODELS}
    seen: set[str] = set()
    out: list[ModelInfo] = []
    for item in raw_data:
        if not isinstance(item, dict):
            continue
        model_id = strip_go_prefix(str(item.get("id") or ""))
        if not model_id or model_id in seen:
            continue
        model_type = str(item.get("type") or "chat").strip().lower()
        if model_type != "chat":
            continue
        if str(item.get("status") or "").strip().lower() == "deprecated":
            continue
        seen.add(model_id)
        if model_id in known:
            out.append(known[model_id])
            continue
        label = str(item.get("name") or item.get("display_name") or model_id).strip() or model_id
        out.append(ModelInfo(id=model_id, label=label, tier=guess_tier(model_id)))
    return out


async def fetch_go_models(timeout: float = HTTP_TIMEOUT) -> list[ModelInfo]:
    """Fetch the public OpenCode Go chat model catalog."""
    headers = {"Accept": "application/json", "User-Agent": HTTP_USER_AGENT}
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        resp = await client.get(GO_MODELS_URL, headers=headers)
        resp.raise_for_status()
        return parse_go_models_payload(resp.json())


# ---------------------------------------------------------------------------
# Usage / plan limits probe (https://opencode.ai/zen/go/v1/usage)
# ---------------------------------------------------------------------------


ALL_USAGE_WINDOWS = ("opencode_go_five_hour", "opencode_go_seven_day", "opencode_go_monthly")


def _usage_window(raw_ratio: float, name: str, resets_at: Any) -> LimitWindow:
    clamped = max(0.0, min(1.0, raw_ratio))
    exhausted = clamped >= 1.0
    # Never round a strictly below-limit value up to 1.0 so consumers checking utilization >= 1 agree with status.
    used = 1.0 if exhausted else min(0.9999, round(clamped, 4))
    return LimitWindow(
        name=name,
        utilization=used,
        resets_at=parse_timestamp(resets_at),
        status="rejected" if exhausted else None,
    )


def _percent_meter_window(meter: Any, name: str) -> LimitWindow | None:
    if not isinstance(meter, dict):
        return None
    raw_pct = meter.get("percent")
    if isinstance(raw_pct, bool) or not isinstance(raw_pct, (int, float)) or not math.isfinite(raw_pct):
        return None
    return _usage_window(float(raw_pct) / 100.0, name, meter.get("resetsAt"))


def _micro_cents_window(meter: Any, name: str) -> LimitWindow | None:
    if not isinstance(meter, dict):
        return None
    try:
        used_raw = float(meter["usedMicroCents"])
        limit_raw = float(meter["limitMicroCents"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(used_raw) and math.isfinite(limit_raw)) or limit_raw <= 0:
        return None
    return _usage_window(used_raw / limit_raw, name, meter.get("resetsAt"))


def parse_usage_report(payload: Any) -> tuple[list[LimitWindow], bool]:
    """Parse ``GET https://opencode.ai/zen/go/v1/usage`` into ``(windows, complete)``.

    ``complete`` is True only when all three Go plan windows (rolling 5h, weekly, monthly) were parsed.
    """
    if not isinstance(payload, dict):
        return [], False
    usage = payload.get("usage")
    if isinstance(usage, dict):
        windows = [
            w
            for w in (
                _percent_meter_window(usage.get("rolling"), "opencode_go_five_hour"),
                _percent_meter_window(usage.get("weekly"), "opencode_go_seven_day"),
                _percent_meter_window(usage.get("monthly"), "opencode_go_monthly"),
            )
            if w is not None
        ]
        if windows:
            return windows, len(windows) == len(ALL_USAGE_WINDOWS)
    access = payload.get("access")
    meters = access.get("meters") if isinstance(access, dict) else None
    if isinstance(meters, dict):
        windows = [
            w
            for w in (
                _micro_cents_window(meters.get("fiveHour"), "opencode_go_five_hour"),
                _micro_cents_window(meters.get("week"), "opencode_go_seven_day"),
                _micro_cents_window(meters.get("month"), "opencode_go_monthly"),
            )
            if w is not None
        ]
        if windows:
            return windows, len(windows) == len(ALL_USAGE_WINDOWS)
    return [], False


def parse_usage_windows(payload: Any) -> list[LimitWindow]:
    """Parse ``GET https://opencode.ai/zen/go/v1/usage`` into PlainBoard ``LimitWindow`` objects."""
    return parse_usage_report(payload)[0]


def _read_error_type(body: str) -> str | None:
    if not body or len(body) > MAX_ERROR_BODY_CHARS:
        return None
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    err = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(err, dict) and isinstance(err.get("type"), str):
        return err["type"]
    return None


async def fetch_go_usage_report(api_key: str, *, timeout: float = HTTP_TIMEOUT) -> tuple[str, list[LimitWindow], bool]:
    """Probe OpenCode Go usage limits. Returns ``(status, windows, complete)`` where status is
    ``"ok"``, ``"unauthorized"``, ``"no_subscription"``, or ``"failed"``. Never logs the key."""
    key = (api_key or "").strip()
    if not key:
        return "unauthorized", [], False
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": HTTP_USER_AGENT,
    }
    resp: httpx.Response | None = None
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        for attempt in range(2):
            try:
                resp = await client.get(GO_USAGE_URL, headers=headers)
                break
            except httpx.TransportError:
                if attempt == 0:
                    await asyncio.sleep(USAGE_RETRY_DELAY_SECONDS)
                    continue
                return "failed", [], False
            except Exception:
                return "failed", [], False
    if resp is None:
        return "failed", [], False

    body = resp.text[: MAX_USAGE_PAYLOAD_CHARS + 1]
    if resp.status_code >= 400 or resp.status_code < 200:
        err_type = _read_error_type(body)
        if err_type == "EntitlementError":
            return "no_subscription", [], False
        if err_type == "AuthError" or resp.status_code == 401:
            return "unauthorized", [], False
        return "failed", [], False

    if len(body) > MAX_USAGE_PAYLOAD_CHARS:
        return "failed", [], False
    try:
        data = json.loads(body)
    except ValueError:
        if "text/html" in (resp.headers.get("content-type") or "").lower():
            return "unauthorized", [], False
        return "failed", [], False
    windows, complete = parse_usage_report(data)
    if not windows:
        if "text/html" in (resp.headers.get("content-type") or "").lower():
            return "unauthorized", [], False
        return "failed", [], False
    return "ok", windows, complete


async def fetch_go_usage(api_key: str, *, timeout: float = HTTP_TIMEOUT) -> tuple[str, list[LimitWindow]]:
    status, windows, _complete = await fetch_go_usage_report(api_key, timeout=timeout)
    return status, windows


def _key_digest(api_key: str) -> str:
    return hashlib.sha256(f"opencode-go\0{api_key}".encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Isolated config dirs, environment & MCP server config
# ---------------------------------------------------------------------------


class ConfigDirs:
    """Private ``OPENCODE_CONFIG_DIR`` per active run, keyed by system prompt hash so the path
    stays identical across turns (keeping provider prompt caches warm)."""

    def __init__(self) -> None:
        self._used: set[str] = set()

    @contextlib.contextmanager
    def take(self, key: str) -> Iterator[Path]:
        n = 0
        while (name := f"opencode-{key}" + (f"-{n}" if n else "")) in self._used:
            n += 1
        self._used.add(name)
        signins.ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(signins.ROOT, 0o700)
        path = signins.ROOT / name
        shutil.rmtree(path, ignore_errors=True)
        path.mkdir(mode=0o700, parents=True)
        try:
            yield path
        finally:
            self._used.discard(name)
            shutil.rmtree(path, ignore_errors=True)


CONFIG_DIRS = ConfigDirs()


def config_key(system_prompt: str, toolset: str = "full") -> str:
    return hashlib.sha256(f"{toolset}\0{system_prompt}".encode()).hexdigest()[:16]


def prepare_config_dir(config_dir: Path, system_prompt: str) -> Path | None:
    """Write ``AGENTS.md`` into ``config_dir`` so OpenCode 2.x (and 1.x via ``instructions``) loads it."""
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(config_dir, 0o700)
    if not system_prompt.strip():
        return None
    agents_md = config_dir / "AGENTS.md"
    agents_md.write_text(system_prompt, encoding="utf-8")
    return agents_md


def inline_config(instructions_file: Path | None, *, ask_all_permissions: bool = False) -> dict[str, Any]:
    """Build ``OPENCODE_CONFIG_CONTENT`` compatible with OpenCode 1.x and 2.x."""
    cfg: dict[str, Any] = {"autoupdate": False, "share": "disabled"}
    if instructions_file is not None:
        cfg["instructions"] = [str(instructions_file)]
    if ask_all_permissions:
        # Ask rather than hard-deny: some models reject hard deny rules (T3 Code v2/textGeneration.ts),
        # and session/request_permission enforces exact per-toolset / deny-all policy.
        cfg["permission"] = {"*": "ask"}
    return cfg


def build_env(
    creds: Credentials,
    base_env: dict[str, str],
    *,
    config_dir: Path,
    data_home: Path,
    state_home: Path,
    instructions_file: Path | None = None,
    ask_all_permissions: bool = False,
    require_api_key: bool = True,
) -> dict[str, str]:
    """Build an isolated subprocess environment for ``opencode acp``."""
    env = {
        k: v
        for k, v in base_env.items()
        if k.upper() not in REMOVED_ENV_KEYS and not any(k.upper().startswith(p) for p in REMOVED_ENV_PREFIXES)
    }
    api_key = (creds.opencode_api_key or "").strip()
    if require_api_key and not api_key:
        raise OpenCodeError("OpenCode Go API key is not configured (Settings → Subscriptions → OpenCode Go).")
    if api_key:
        env["OPENCODE_API_KEY"] = api_key
        env["OPENCODE_AUTH_CONTENT"] = json.dumps({GO_PROVIDER_ID: {"type": "api", "key": api_key}})

    for directory in (config_dir, data_home, state_home):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)

    env["OPENCODE_CONFIG_DIR"] = str(config_dir)
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(inline_config(instructions_file, ask_all_permissions=ask_all_permissions))
    env["XDG_CONFIG_HOME"] = str(config_dir)
    env["XDG_DATA_HOME"] = str(data_home)
    env["XDG_STATE_HOME"] = str(state_home)
    env["OPENCODE_CLIENT"] = "acp"
    env["OPENCODE_ENABLE_QUESTION_TOOL"] = "false"
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "true"
    env["OPENCODE_DISABLE_TERMINAL_TITLE"] = "true"
    env["NO_BROWSER"] = "true"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def external_mcp_config(server: McpServerSpec, *, allow_sse: bool = False) -> dict[str, Any] | None:
    """Format an external MCP server for OpenCode ACP ``session/new`` / ``session/resume``.

    OpenCode 2.x accepts stdio (without a ``type`` field) and ``http`` servers and rejects ``sse``
    with ``InvalidRequestError``, so SSE servers are skipped unless the server advertises ``sse: true``.
    Remote servers carrying headers must use ``https://`` so credentials are never sent in cleartext.
    """
    if server.transport == "stdio":
        return {
            "name": server.name,
            "command": server.command or "",
            "args": list(server.args),
            "env": [{"name": k, "value": v} for k, v in server.env.items()],
        }
    url = (server.url or "").strip()
    try:
        scheme = urllib.parse.urlsplit(url).scheme
    except ValueError:
        log.warning("Skipping remote MCP server '%s': invalid URL", server.name)
        return None
    if server.headers and scheme != "https":
        log.warning("Skipping remote MCP server '%s': refusing to send headers over non-HTTPS URL", server.name)
        return None
    if server.transport == "sse":
        if not allow_sse:
            log.warning("Skipping SSE MCP server '%s': OpenCode ACP does not advertise SSE MCP support", server.name)
            return None
        return {
            "type": "sse",
            "name": server.name,
            "url": url,
            "headers": [{"name": k, "value": v} for k, v in server.headers.items()],
        }
    return {
        "type": "http",
        "name": server.name,
        "url": url,
        "headers": [{"name": k, "value": v} for k, v in server.headers.items()],
    }


def mcp_servers_config(spec: RunSpec, bridge_file: Path, *, allow_sse: bool = False) -> list[dict[str, Any]]:
    """PlainBoard stdio MCP bridge plus any supported external MCP servers configured for the agent."""
    servers: list[dict[str, Any]] = []
    for srv in spec.mcp_servers:
        if srv.name == MCP_SERVER_NAME:
            continue
        formatted = external_mcp_config(srv, allow_sse=allow_sse)
        if formatted is not None:
            servers.append(formatted)
    servers.append(
        {
            "name": MCP_SERVER_NAME,
            "command": sys.executable,
            "args": ["-m", "plainboard_runner.mcp_stdio"],
            "env": [{"name": BRIDGE_FILE_ENV, "value": str(bridge_file)}],
        }
    )
    return servers


# ---------------------------------------------------------------------------
# ACP config options helpers
# ---------------------------------------------------------------------------


def flatten_select_options(option: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for entry in option.get("options") or []:
        if not isinstance(entry, dict):
            continue
        if "value" in entry:
            out.append(entry)
        elif isinstance(entry.get("options"), list):
            out.extend(sub for sub in entry["options"] if isinstance(sub, dict) and "value" in sub)
    return out


def find_config_option(
    config_options: list[dict[str, Any]] | None,
    *,
    option_id: str | None = None,
    category: str | None = None,
) -> dict[str, Any] | None:
    for opt in config_options or []:
        if not isinstance(opt, dict) or opt.get("type") != "select":
            continue
        if category and opt.get("category") == category:
            return opt
        if option_id and opt.get("id") == option_id:
            return opt
    return None


def models_from_setup(setup: dict[str, Any]) -> list[ModelInfo]:
    """Extract OpenCode Go models advertised in ACP ``session/new`` ``configOptions``."""
    known = {m.id: m for m in MODELS}
    config = find_config_option(setup.get("configOptions"), option_id="model", category="model")
    if not config:
        return []
    prefix = f"{GO_PROVIDER_ID}/"
    seen: set[str] = set()
    out: list[ModelInfo] = []
    for opt in flatten_select_options(config):
        val = str(opt.get("value") or "").strip()
        if not val.startswith(prefix):
            continue
        bare = val[len(prefix) :]
        if not bare or bare in seen:
            continue
        seen.add(bare)
        if bare in known:
            out.append(known[bare])
            continue
        raw_name = str(opt.get("name") or bare).strip()
        # Strip OpenCode's "OpenCode Go / " or "opencode-go/" label prefix for clean UI display.
        if " / " in raw_name:
            raw_name = raw_name.split(" / ", 1)[1].strip()
        elif raw_name.startswith(prefix):
            raw_name = raw_name[len(prefix) :].strip()
        out.append(ModelInfo(id=bare, label=raw_name or bare, tier=guess_tier(bare)))
    return out


def efforts_from_options(config_options: list[dict[str, Any]] | None) -> list[str]:
    opt = find_config_option(config_options, option_id="effort", category="thought_level")
    if not opt:
        return []
    return [
        val
        for entry in flatten_select_options(opt)
        if (val := str(entry.get("value") or "").strip()) and val.lower() != "default"
    ]


def match_effort(effort: str | None, effort_opt: dict[str, Any] | None) -> str | None:
    """Map PlainBoard's effort level to the closest variant offered by OpenCode's ``effort`` option."""
    if not effort or not effort_opt:
        return None
    values = [str(opt.get("value") or "").strip() for opt in flatten_select_options(effort_opt) if opt.get("value")]
    if not values:
        return None
    by_lower = {v.lower(): v for v in values}
    want = effort.strip().lower()
    if want in by_lower:
        return by_lower[want]
    fallbacks: dict[str, tuple[str, ...]] = {
        "max": ("xhigh", "high", "medium", "default"),
        "xhigh": ("max", "high", "medium", "default"),
        "minimal": ("low", "off", "none", "default"),
        "low": ("minimal", "medium", "default"),
        "medium": ("high", "low", "default"),
        "high": ("xhigh", "max", "medium", "default"),
    }
    for candidate in fallbacks.get(want, ()):
        if candidate in by_lower:
            return by_lower[candidate]
    return None


def bound_command_line(text: str, limit: int = COMMAND_LINE_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}{COMMAND_TRUNCATED_SUFFIX}"


def bound_output_tail(text: str, limit: int = TOOL_RESULT_PREVIEW_CHARS) -> str:
    if len(text) <= limit:
        return text
    keep = max(0, limit - len(OUTPUT_TRUNCATED_PREFIX))
    return f"{OUTPUT_TRUNCATED_PREFIX}{text[-keep:]}" if keep else text[-limit:]


# ---------------------------------------------------------------------------
# ACP stdio JSON-RPC client
# ---------------------------------------------------------------------------


class AcpServer:
    """One ``opencode acp`` subprocess communicating via ACP JSON-RPC 2.0 over stdio."""

    def __init__(
        self,
        creds: Credentials,
        *,
        config_dir: Path,
        data_home: Path,
        state_home: Path,
        instructions_file: Path | None = None,
        ask_all_permissions: bool = False,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        binary: str | None = None,
        require_api_key: bool = True,
    ) -> None:
        self.creds = creds
        self.config_dir = config_dir
        self.data_home = data_home
        self.state_home = state_home
        self.instructions_file = instructions_file
        self.ask_all_permissions = ask_all_permissions
        self.extra_env = env or {}
        self.cwd = cwd
        self.binary = binary
        self.require_api_key = require_api_key
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=40)
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._messages: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._ids = 0
        self._tasks: list[asyncio.Task[None]] = []
        self.init_result: dict[str, Any] = {}

    @property
    def supports_steering(self) -> bool:
        meta = self.init_result.get("_meta")
        steering = meta.get("steering") if isinstance(meta, dict) else None
        return isinstance(steering, dict) and steering.get("supported") is True

    @property
    def supports_resume(self) -> bool:
        caps = self.init_result.get("agentCapabilities")
        sess = caps.get("sessionCapabilities") if isinstance(caps, dict) else None
        return isinstance(sess, dict) and "resume" in sess and sess["resume"] is not None

    @property
    def supports_delete(self) -> bool:
        caps = self.init_result.get("agentCapabilities")
        sess = caps.get("sessionCapabilities") if isinstance(caps, dict) else None
        return isinstance(sess, dict) and "delete" in sess and sess["delete"] is not None

    @property
    def supports_sse_mcp(self) -> bool:
        caps = self.init_result.get("agentCapabilities")
        mcp = caps.get("mcpCapabilities") if isinstance(caps, dict) else None
        return isinstance(mcp, dict) and mcp.get("sse") is True

    async def __aenter__(self) -> AcpServer:
        merged_base = {**os.environ, **self.extra_env}
        env = build_env(
            self.creds,
            merged_base,
            config_dir=self.config_dir,
            data_home=self.data_home,
            state_home=self.state_home,
            instructions_file=self.instructions_file,
            ask_all_permissions=self.ask_all_permissions,
            require_api_key=self.require_api_key,
        )
        raw_bin = self.binary or opencode_cli.binary()
        resolved_bin = shutil.which(raw_bin) or raw_bin
        args = [resolved_bin, "acp"]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=str(self.cwd) if self.cwd else None,
                limit=MAX_LINE_BYTES,
            )
        except FileNotFoundError as exc:
            raise OpenCodeError("The OpenCode CLI (opencode) is not installed in the runner.") from exc
        self._tasks = [asyncio.create_task(self._read()), asyncio.create_task(self._read_stderr())]
        try:
            init = await self.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "plainboard", "title": "PlainBoard", "version": "0.1"},
                },
                timeout=STARTUP_TIMEOUT,
            )
            self.init_result = init if isinstance(init, dict) else {}
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        proc = self._proc
        if proc and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.stdin.close()  # type: ignore[union-attr]
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    proc.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=5)
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()

    def stderr(self) -> str:
        return "\n".join(self.stderr_tail)

    async def _read(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            while line := await self._proc.stdout.readline():
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" not in message and "id" in message:
                    future = self._pending.pop(message["id"], None)
                    if future and not future.done():
                        if "error" in message and message["error"] is not None:
                            err = message["error"]
                            code = err.get("code") if isinstance(err, dict) else None
                            data = err.get("data") if isinstance(err, dict) else None
                            raw_msg = (err.get("message") if isinstance(err, dict) else str(err)) or "OpenCode request failed"
                            status = data.get("status") if isinstance(data, dict) and isinstance(data.get("status"), int) else None
                            msg = readable_error_message(raw_msg, status=status)
                            future.set_exception(OpenCodeError(msg, rpc_code=code, rpc_data=data))
                        else:
                            future.set_result(message.get("result"))
                else:
                    await self._messages.put(message)
        finally:
            error = OpenCodeError(f"OpenCode exited\n{self.stderr()}".strip())
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(error)
            self._pending.clear()
            await self._messages.put(None)

    async def _read_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        while line := await self._proc.stderr.readline():
            self.stderr_tail.append(line.decode(errors="replace").rstrip())

    async def _send(self, message: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        self._proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    def start_request(self, method: str, params: dict[str, Any] | None = None) -> asyncio.Future[Any]:
        self._ids += 1
        req_id = self._ids
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params

        async def _write() -> None:
            try:
                await self._send(payload)
            except BaseException as exc:
                self._pending.pop(req_id, None)
                if not future.done():
                    future.set_exception(exc)

        asyncio.create_task(_write())
        return future

    async def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = REQUEST_TIMEOUT) -> Any:
        future = self.start_request(method, params)
        return await asyncio.wait_for(future, timeout)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._send(payload)

    async def respond(self, request_id: Any, result: Any = None, error: str | None = None, code: int = -32601) -> None:
        if error is not None:
            await self._send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": error}})
        else:
            await self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def next(self, timeout: float | None = None) -> dict[str, Any] | None:
        return await asyncio.wait_for(self._messages.get(), timeout)

    def drain_nowait(self) -> list[dict[str, Any] | None]:
        items: list[dict[str, Any] | None] = []
        while True:
            try:
                items.append(self._messages.get_nowait())
            except asyncio.QueueEmpty:
                return items

    async def set_config_option(self, session_id: str, config_id: str, value: str) -> dict[str, Any]:
        res = await self.request("session/set_config_option", {"sessionId": session_id, "configId": config_id, "value": value})
        return res if isinstance(res, dict) else {}


# ---------------------------------------------------------------------------
# Tool identity, MCP normalization & permissions
# ---------------------------------------------------------------------------


def normalize_mcp_tool_name(name: str, servers: list[str]) -> str | None:
    """Translate OpenCode's MCP tool name (``<server>_<tool>`` or ``mcp_<server>_<tool>``) into
    PlainBoard's canonical ``mcp__<server>__<tool>``."""
    raw = (name or "").strip()
    if not raw:
        return None
    for server in sorted(servers, key=len, reverse=True):
        safe = re.sub(r"[^a-zA-Z0-9_\-.:]", "_", server)
        for prefix in (f"mcp__{server}__", f"mcp__{safe}__", f"mcp_{server}_", f"mcp_{safe}_", f"{server}_", f"{safe}_"):
            if raw.startswith(prefix) and len(raw) > len(prefix):
                return f"mcp__{server}__{raw[len(prefix) :]}"
    return None


def _is_plainboard_mcp_call(tool_call: dict[str, Any]) -> bool:
    for candidate in (tool_call.get("name"), tool_call.get("title")):
        if isinstance(candidate, str) and normalize_mcp_tool_name(candidate, [MCP_SERVER_NAME]) is not None:
            return True
    raw = tool_call.get("rawInput")
    return isinstance(raw, dict) and raw.get("ServerName") == MCP_SERVER_NAME


def _command_from_tool_call(tool_call: dict[str, Any]) -> str | None:
    raw = tool_call.get("rawInput")
    if isinstance(raw, dict):
        cmd = raw.get("command") or raw.get("cmd") or raw.get("CommandLine")
        if isinstance(cmd, list):
            return " ".join(str(p) for p in cmd)
        if isinstance(cmd, str) and cmd.strip():
            return cmd.strip()
    title = str(tool_call.get("title") or "").strip()
    return title if title and title.lower() not in ("shell", "bash") else None


def _pick_option(options: list[dict[str, Any]], *kinds: str) -> str | None:
    for want in kinds:
        for opt in options:
            if isinstance(opt, dict) and opt.get("kind") == want and str(opt.get("optionId") or "").strip():
                return str(opt["optionId"])
    return None


async def answer_server_request(
    server: AcpServer,
    message: dict[str, Any],
    *,
    toolset: str = "full",
    deny_all: bool = False,
    cancelled: bool = False,
) -> None:
    """Answer agent-initiated JSON-RPC requests (permissions, elicitations) according to ``toolset``."""
    method = message.get("method")
    req_id = message.get("id")
    params = message.get("params") or {}
    if method == "session/request_permission":
        if cancelled:
            # ACP requires pending permission requests to be answered with the cancelled outcome.
            await server.respond(req_id, {"outcome": {"outcome": "cancelled"}})
            return
        tool_call = params.get("toolCall") or {}
        options = params.get("options") or []
        if deny_all:
            allowed = False
        elif toolset == "none":
            allowed = _is_plainboard_mcp_call(tool_call)
        elif toolset == "read":
            kind = str(tool_call.get("kind") or "")
            if _is_plainboard_mcp_call(tool_call) or kind in READ_ONLY_KINDS:
                allowed = True
            elif kind == "execute":
                cmd = _command_from_tool_call(tool_call)
                allowed = bool(cmd and read_only.allowed(cmd))
            else:
                allowed = False
        else:
            allowed = True

        if allowed:
            # In read/none modes, never select allow_always so a remembered rule cannot bypass later checks.
            order = ("allow_once",) if toolset in ("read", "none") else ("allow_always", "allow_once")
            opt_id = _pick_option(options, *order)
            if opt_id:
                await server.respond(req_id, {"outcome": {"outcome": "selected", "optionId": opt_id}})
                return
        reject_id = _pick_option(options, "reject_once", "reject_always")
        if reject_id:
            await server.respond(req_id, {"outcome": {"outcome": "selected", "optionId": reject_id}})
        else:
            await server.respond(req_id, {"outcome": {"outcome": "cancelled"}})
    elif method == "elicitation/create":
        await server.respond(req_id, {"action": "decline"})
    else:
        await server.respond(req_id, error=f"PlainBoard does not handle {method}")


# ---------------------------------------------------------------------------
# ACP notification -> PlainBoard RunEvent mapper
# ---------------------------------------------------------------------------


def _has_substantive_input(raw: Any) -> bool:
    """OpenCode emits an initial ``tool_call`` with ``rawInput: {}`` or ``{"cwd": ...}`` before
    streaming the actual command/path in the first ``in_progress`` update."""
    if not isinstance(raw, dict):
        return False
    return any(k not in ("cwd", "workdir") and v not in (None, "") for k, v in raw.items())


def _extract_tool_identity(update: dict[str, Any], tracked: dict[str, Any], servers: list[str]) -> tuple[str, dict[str, Any]]:
    raw_name = str(update.get("name") or tracked.get("name") or "").strip()
    kind = str(update.get("kind") or tracked.get("kind") or "").strip()
    title = str(update.get("title") or tracked.get("title") or "").strip()
    raw = update.get("rawInput") if isinstance(update.get("rawInput"), dict) else tracked.get("rawInput")
    raw_dict = raw if isinstance(raw, dict) else {}

    # 1. MCP tools (<server>_<tool>, mcp_<server>_<tool>, or ServerName/ToolName)
    if isinstance(raw_dict.get("ServerName"), str) and isinstance(raw_dict.get("ToolName"), str):
        args = raw_dict.get("Arguments") or raw_dict.get("arguments")
        return f"mcp__{raw_dict['ServerName']}__{raw_dict['ToolName']}", args if isinstance(args, dict) else {}
    for candidate in (raw_name, title):
        if mcp := normalize_mcp_tool_name(candidate, servers):
            return mcp, raw_dict

    canonical = raw_name.lower()
    if canonical == "bash":
        canonical = "shell"
    elif canonical == "apply_patch":
        canonical = "patch"
    elif canonical == "task":
        canonical = "subagent"

    # 2. Shell / command execution
    cmd = raw_dict.get("command") or raw_dict.get("cmd") or raw_dict.get("CommandLine")
    if isinstance(cmd, list):
        cmd = " ".join(str(part) for part in cmd)
    if canonical == "shell" or kind == "execute" or isinstance(cmd, str):
        command_str = bound_command_line(str(cmd).strip()) if isinstance(cmd, str) and cmd.strip() else bound_command_line(title)
        return "Bash", {"command": command_str}

    # 3. File edits / writes / patches
    if canonical in ("edit", "write", "patch") or kind in ("edit", "delete", "move"):
        content = update.get("content") or tracked.get("content") or []
        for entry in content if isinstance(content, list) else []:
            if isinstance(entry, dict) and entry.get("type") == "diff" and isinstance(entry.get("path"), str):
                if entry.get("oldText") is None and isinstance(entry.get("newText"), str):
                    return "Write", {"file_path": entry["path"], "content": entry["newText"]}
                return "Edit", {
                    "file_path": entry["path"],
                    "old_string": str(entry.get("oldText") or ""),
                    "new_string": str(entry.get("newText") or ""),
                }
        path = raw_dict.get("path") or raw_dict.get("filePath") or raw_dict.get("file_path")
        if isinstance(path, str):
            if canonical == "write" or "content" in raw_dict:
                return "Write", {"file_path": path, "content": str(raw_dict.get("content") or "")}
            old_str = raw_dict.get("oldString") if "oldString" in raw_dict else raw_dict.get("old_string")
            new_str = raw_dict.get("newString") if "newString" in raw_dict else raw_dict.get("new_string")
            if old_str is not None and new_str is not None:
                return "Edit", {"file_path": path, "old_string": str(old_str), "new_string": str(new_str)}
            return "Edit", {"file_path": path}
        locs = update.get("locations") or tracked.get("locations") or []
        files = [loc["path"] for loc in locs if isinstance(loc, dict) and isinstance(loc.get("path"), str)]
        if canonical == "patch" and "patchText" in raw_dict:
            return "Edit", {"files": files, "patch": str(raw_dict["patchText"])} if files else raw_dict
        return "Edit", {"files": files} if files else raw_dict

    # 4. Read / Glob / Grep / Web / Subagent
    if canonical == "read" or kind == "read":
        path = raw_dict.get("path") or raw_dict.get("filePath") or raw_dict.get("file_path")
        if not path:
            locs = update.get("locations") or tracked.get("locations") or []
            if locs and isinstance(locs[0], dict):
                path = locs[0].get("path")
        return "Read", {"file_path": str(path)} if path else raw_dict
    if canonical == "glob":
        return "Glob", raw_dict
    if canonical == "grep":
        return "Grep", raw_dict
    if canonical == "webfetch" or kind == "fetch":
        return "WebFetch", raw_dict
    if canonical == "websearch":
        return "WebSearch", raw_dict
    if canonical == "subagent" or kind == "think":
        return "Task", raw_dict
    if kind == "search":
        return "Search", raw_dict
    return raw_name or title or kind or "Tool", raw_dict


def _extract_exit_code(raw_output: Any) -> int | None:
    if not isinstance(raw_output, dict):
        return None
    for candidate in (
        raw_output.get("exitCode"),
        raw_output.get("exit_code"),
        (raw_output.get("metadata") or {}).get("exit") if isinstance(raw_output.get("metadata"), dict) else None,
        (raw_output.get("metadata") or {}).get("exitCode") if isinstance(raw_output.get("metadata"), dict) else None,
    ):
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
    return None


def _extract_tool_output(update: dict[str, Any]) -> tuple[str, bool]:
    """Extract bounded tool output and detect non-zero shell exit codes even when status is ``completed``."""
    parts: list[str] = []
    content = update.get("content")
    if isinstance(content, list):
        for entry in content:
            if not isinstance(entry, dict):
                continue
            if entry.get("type") == "content":
                inner = entry.get("content")
                if isinstance(inner, dict) and inner.get("type") == "text" and inner.get("text"):
                    parts.append(str(inner["text"]))
            elif entry.get("type") == "diff" and entry.get("path"):
                parts.append(f"updated {entry['path']}")
    raw = update.get("rawOutput")
    exit_code = _extract_exit_code(raw)
    if not parts and raw is not None:
        if isinstance(raw, str):
            parts.append(raw)
        elif isinstance(raw, dict):
            meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            text = (
                raw.get("output")
                or raw.get("stdout")
                or raw.get("combinedOutput")
                or raw.get("content")
                or raw.get("error")
                or meta.get("output")
            )
            if isinstance(text, str) and text:
                parts.append(text)
    if exit_code not in (None, 0):
        marker = f"[exit code {exit_code}]"
        if not any(marker in p for p in parts):
            parts.append(marker)
    status = str(update.get("status") or "")
    is_error = status != "completed" or (exit_code is not None and exit_code != 0)
    return bound_output_tail("\n".join(parts).strip()), is_error


class EventMapper:
    """Translates OpenCode ACP ``session/update`` notifications into PlainBoard ``RunEvent``s."""

    def __init__(self, session_id: str, servers: list[str] | None = None) -> None:
        self.session_id = session_id
        self.servers = list(servers) if servers else [MCP_SERVER_NAME]
        self.context_tokens = 0
        self.last_text: str | None = None
        self.model_calls = 0
        self.open_tools: set[str] = set()
        self._emitted_tools: set[str] = set()
        self._finished_tools: set[str] = set()
        self._tracked_tools: dict[str, dict[str, Any]] = {}
        self._text_buf: list[str] = []
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_creation_tokens = 0

    def flush_text(self) -> list[RunEvent]:
        if not self._text_buf:
            return []
        text = "".join(self._text_buf)
        self._text_buf.clear()
        if text.strip():
            self.last_text = text
            return [AssistantTextEvent(text=text)]
        return []

    def add_prompt_usage(self, usage: dict[str, Any] | None) -> None:
        """Accumulate OpenCode per-prompt token usage.

        OpenCode 2 reports uncached ``inputTokens``, ``cachedReadTokens``, ``cachedWriteTokens``,
        ``outputTokens`` (answer tokens), and ``thoughtTokens`` (reasoning tokens), with
        ``totalTokens = input + output + thought + cachedRead + cachedWrite``.
        """
        if not isinstance(usage, dict):
            return
        self.input_tokens += max(0, int(usage.get("inputTokens") or 0))
        self.cache_read_tokens += max(0, int(usage.get("cachedReadTokens") or 0))
        self.cache_creation_tokens += max(0, int(usage.get("cachedWriteTokens") or 0))
        self.output_tokens += max(0, int(usage.get("outputTokens") or 0)) + max(0, int(usage.get("thoughtTokens") or 0))
        self.model_calls += 1

    def map(self, method: str, params: dict[str, Any]) -> list[RunEvent]:
        if method != "session/update":
            return []
        if params.get("sessionId") not in (None, self.session_id):
            return []
        upd = params.get("update")
        if not isinstance(upd, dict):
            return []
        kind = upd.get("sessionUpdate")
        events: list[RunEvent] = []

        if kind == "agent_message_chunk":
            content = upd.get("content")
            if isinstance(content, dict) and content.get("type") == "text":
                chunk = content.get("text") or ""
                if chunk:
                    self._text_buf.append(chunk)
                    events.append(TextDeltaEvent(text=chunk))

        elif kind in ("tool_call", "tool_call_update"):
            tool_id = str(upd.get("toolCallId") or "").strip()
            if not tool_id:
                return []
            tracked = self._tracked_tools.setdefault(tool_id, {})
            for field in ("name", "title", "kind", "rawInput", "content", "locations", "_meta"):
                if upd.get(field) is not None:
                    tracked[field] = upd[field]
            status = str(upd.get("status") or ("pending" if kind == "tool_call" else ""))
            terminal = status in ("completed", "failed", "cancelled")
            if not terminal:
                self.open_tools.add(tool_id)
            should_emit = (
                tool_id not in self._emitted_tools
                and (terminal or status == "in_progress" or _has_substantive_input(tracked.get("rawInput")))
            )
            if should_emit:
                events.extend(self.flush_text())
                name, tool_input = _extract_tool_identity(upd, tracked, self.servers)
                self._emitted_tools.add(tool_id)
                if not terminal:
                    self.open_tools.add(tool_id)
                events.append(ToolUseEvent(id=tool_id, name=name, input=tool_input))
            if terminal and tool_id not in self._finished_tools:
                self._finished_tools.add(tool_id)
                self.open_tools.discard(tool_id)
                output, is_error = _extract_tool_output(upd)
                events.append(ToolResultEvent(tool_use_id=tool_id, content=output, is_error=is_error))

        elif kind == "usage_update":
            used = int(upd.get("used") or 0)
            if used > 0:
                self.context_tokens = used
                events.append(UsageEvent(context_tokens=used))

        elif kind == "compaction_update" and upd.get("status") == "completed":
            events.extend(self.flush_text())
            events.append(CompactionEvent(tokens_before=self.context_tokens))

        elif kind == "session_info_update":
            meta = upd.get("_meta")
            compaction = meta.get("opencode/compaction") if isinstance(meta, dict) else None
            if isinstance(compaction, dict) and compaction.get("status") == "completed":
                events.extend(self.flush_text())
                events.append(CompactionEvent(tokens_before=self.context_tokens))

        return events

    def result(self, *, is_error: bool = False, error: str | None = None, session_id: str | None = None) -> ResultEvent:
        return ResultEvent(
            session_id=session_id if session_id is not None else self.session_id,
            is_error=is_error,
            error=error if is_error else None,
            text=None if is_error else self.last_text,
            num_turns=self.model_calls or (1 if self.last_text or self._emitted_tools else 0),
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_read_tokens=self.cache_read_tokens,
            cache_creation_tokens=self.cache_creation_tokens,
            context_tokens=self.context_tokens,
        )


# ---------------------------------------------------------------------------
# Prompt failure classification & read-only SQLite fallback (Orca)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PromptFailure:
    message: str
    is_quota: bool = False
    reset_at: int | None = None
    is_auth: bool = False


def read_sqlite_prompt_failure(data_home: Path | None, session_id: str, started_ms: int, failed_ms: int) -> dict[str, Any] | None:
    """Read-only fallback inspection of OpenCode 2's ``session_message`` table when an ACP error
    lacks detail (mirrors Orca's ``readOpenCodePromptFailure``)."""
    if data_home is None or not session_id:
        return None
    db_path = data_home / "opencode" / "opencode.db"
    if not db_path.is_file() or db_path.is_symlink():
        return None
    uri = f"file:{urllib.parse.quote(str(db_path))}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.1)
        conn.execute("PRAGMA busy_timeout = 100")
        has_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_message'").fetchone()
        if not has_table:
            return None
        row = conn.execute(
            """
            WITH input AS (
                SELECT seq AS input_seq, time_created AS input_created FROM session_message
                WHERE session_id = ? AND type = 'user' ORDER BY seq DESC LIMIT 1
            ), outcome AS (
                SELECT seq, data, time_created FROM session_message
                WHERE session_id = ? AND type IN ('assistant', 'idle') ORDER BY seq DESC LIMIT 1
            )
            SELECT
                CASE WHEN json_valid(data) THEN substr(json_extract(data, '$.error.type'), 1, 128) END,
                CASE WHEN json_valid(data) THEN substr(json_extract(data, '$.error.message'), 1, 4096) END,
                CASE WHEN json_valid(data) THEN json_extract(data, '$.error.status') END,
                time_created,
                CASE WHEN json_valid(data) THEN json_extract(data, '$.error.retryAfterMs') END,
                CASE WHEN json_valid(data) THEN substr(json_extract(data, '$.error.response.body'), 1, 16384) END
            FROM outcome, input
            WHERE input_seq < seq
              AND input_created >= ? AND input_created <= ?
              AND time_created >= ? AND time_created <= ?
            """,
            (session_id, session_id, started_ms - 5_000, failed_ms + 5_000, started_ms - 5_000, failed_ms + 5_000),
        ).fetchone()
        if not row or not row[0]:
            return None
        return {
            "errorName": str(row[0]),
            "message": str(row[1] or ""),
            "status": int(row[2]) if isinstance(row[2], int) else None,
            "createdAt": int(row[3]) if isinstance(row[3], int) else None,
            "retryAfterMs": int(row[4]) if isinstance(row[4], (int, float)) and row[4] >= 0 else None,
            "body": str(row[5]) if isinstance(row[5], str) else None,
        }
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()


def classify_prompt_error(
    exc: OpenCodeError,
    now: float,
    *,
    data_home: Path | None = None,
    session_id: str = "",
    started_ms: int = 0,
) -> PromptFailure:
    """Classify an ACP ``session/prompt`` JSON-RPC error into auth, quota/rate-limit, or general failure."""
    data = dict(exc.rpc_data)
    body: str | None = None
    if not data.get("errorName") and data_home is not None and session_id and started_ms:
        if db_info := read_sqlite_prompt_failure(data_home, session_id, started_ms, int(now * 1000)):
            data.setdefault("errorName", db_info.get("errorName"))
            data.setdefault("status", db_info.get("status"))
            data.setdefault("retryAfterMs", db_info.get("retryAfterMs"))
            body = db_info.get("body")
            if db_info.get("message") and (not str(exc) or str(exc).lower() in ("internal error", "opencode prompt failed")):
                exc = OpenCodeError(db_info["message"], rpc_code=exc.rpc_code, rpc_data=data)

    error_name = str(data.get("errorName") or "")
    status = data.get("status") if isinstance(data.get("status"), int) else None
    msg = readable_error_message(str(exc), status=status, body=body)

    if exc.rpc_code == -32000 or error_name == "provider.auth" or status == 401:
        return PromptFailure(
            message="OpenCode Go authentication failed. Check your API key in Settings → Subscriptions.",
            is_auth=True,
        )

    is_billing = status == 402 or any(pat.search(msg) for pat in NON_RESET_QUOTA_PATTERNS)
    if not is_billing and (error_name in QUOTA_ERROR_NAMES or status == 429):
        reset_at = parse_timestamp(data.get("resetsAt"))
        if reset_at is None:
            retry_ms = data.get("retryAfterMs")
            if isinstance(retry_ms, (int, float)) and not isinstance(retry_ms, bool) and retry_ms >= 0:
                reset_at = int(now + retry_ms / 1000.0)
        return PromptFailure(message=msg, is_quota=True, reset_at=reset_at)

    return PromptFailure(message=msg)


# ---------------------------------------------------------------------------
# Turn runner with steering, urgent interrupt, and quota handling
# ---------------------------------------------------------------------------


class TurnRunner:
    """Runs one PlainBoard turn on an OpenCode ACP session."""

    def __init__(
        self,
        server: AcpServer,
        mapper: EventMapper,
        spec: RunSpec,
        initial_prompt: str,
        *,
        data_home: Path | None = None,
    ) -> None:
        self.server = server
        self.mapper = mapper
        self.spec = spec
        self.initial_prompt = initial_prompt
        self.data_home = data_home
        self.interrupted = False
        self._steering_in_flight = False
        self._steering_closed = False
        # ACP reports no model requests, so each prompt and each agent chunk that follows a completed
        # tool wave counts as one. It drives both the reported turn count and the ``max_turns`` budget.
        self._turns_used = 0
        self._tool_wave_done = False
        self._max_turns_hit = False
        self._max_turns_deadline: float | None = None

    def _budget_exhausted(self) -> bool:
        return self.spec.max_turns is not None and self._turns_used >= self.spec.max_turns

    async def _hit_max_turns(self) -> None:
        if self._max_turns_hit:
            return
        self._max_turns_hit = True
        self._max_turns_deadline = time.monotonic() + MAX_TURNS_CANCEL_SECONDS
        # A stalled stdin write must not stop the deadline from ending the run.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                self.server.notify("session/cancel", {"sessionId": self.mapper.session_id}),
                timeout=MAX_TURNS_CANCEL_SECONDS,
            )

    async def _answer(self, msg: dict[str, Any]) -> None:
        """Answer a server request, bounded by the max-turns deadline once the budget is spent."""
        call = answer_server_request(self.server, msg, toolset=self.spec.toolset, cancelled=self._max_turns_hit)
        if self._max_turns_deadline is None:
            await call
            return
        try:
            remaining = max(0.0, self._max_turns_deadline - time.monotonic())
            await asyncio.wait_for(call, timeout=remaining)
        except TimeoutError as exc:
            raise OpenCodeError(f"OpenCode did not stop after reaching the maximum turns ({self.spec.max_turns}).") from exc

    async def _deliver_notices(self) -> None:
        run_id = self.spec.run_id
        if not notices.pending(run_id) or self.interrupted or self._max_turns_hit or self._steering_in_flight:
            return
        if self._budget_exhausted():
            return
        if self.mapper.open_tools:
            if notices.urgent_waiting(run_id) >= NOTICE_GRACE_SECONDS:
                self.interrupted = True
                try:
                    await self.server.notify("session/cancel", {"sessionId": self.mapper.session_id})
                except Exception:
                    self.interrupted = False
                    log.warning("Could not cancel OpenCode run %s", run_id, exc_info=True)
            return
        if not self.server.supports_steering or self._steering_closed:
            return
        pending = notices.take(run_id)
        if not pending:
            return
        self._steering_in_flight = True
        try:
            res = await self.server.request(
                "_session/steering",
                {"sessionId": self.mapper.session_id, "prompt": [{"type": "text", "text": "\n\n".join(text for text, _ in pending)}]},
                timeout=30,
            )
            if isinstance(res, dict) and res.get("outcome") == "promptRequired":
                self._steering_closed = True
                for text, key in pending:
                    notices.push(run_id, text, key=key)
            else:
                notices.mark_read(run_id, pending)
        except Exception:
            for text, key in pending:
                notices.push(run_id, text, key=key)
        finally:
            self._steering_in_flight = False

    def _resume_prompt(self) -> str:
        self.interrupted = False
        self.mapper.open_tools.clear()
        return "\n\n".join([INTERRUPTED, *notices.drain(self.spec.run_id)])

    async def _dispatch(self, method: str, payload: dict[str, Any]) -> AsyncIterator[RunEvent]:
        """Map one incoming ACP message and count the model request a completed tool wave implies.

        Every tool completion is dispatched here, whether it arrives in the live loop or in the
        post-prompt drain, so both paths enforce ``max_turns`` the same way.
        """
        if method == "session/update" and payload.get("sessionId") not in (None, self.mapper.session_id):
            return  # another session's update must not charge this run's turn budget
        upd = payload.get("update") if method == "session/update" and isinstance(payload, dict) else None
        upd_kind = upd.get("sessionUpdate") if isinstance(upd, dict) else None
        if self._tool_wave_done and upd_kind in ("agent_message_chunk", "agent_thought_chunk", "tool_call"):
            self._tool_wave_done = False
            self._turns_used += 1
            if self.spec.max_turns is not None and self._turns_used > self.spec.max_turns:
                await self._hit_max_turns()
        finished_before = len(self.mapper._finished_tools)
        for event in self.mapper.map(method, payload):
            yield event
        if len(self.mapper._finished_tools) > finished_before and not self.mapper.open_tools:
            self._tool_wave_done = True
            if self._budget_exhausted():
                await self._hit_max_turns()

    async def _run_prompt(self, prompt_text: str) -> AsyncIterator[RunEvent | tuple[str, dict[str, Any]]]:
        self._steering_closed = False
        self._tool_wave_done = False
        self._turns_used += 1
        prompt_fut = self.server.start_request(
            "session/prompt",
            {"sessionId": self.mapper.session_id, "prompt": [{"type": "text", "text": prompt_text}]},
        )
        last_activity = time.monotonic()
        next_task: asyncio.Task[dict[str, Any] | None] | None = None
        try:
            while not prompt_fut.done():
                if self._max_turns_deadline is not None and time.monotonic() >= self._max_turns_deadline:
                    # The cancel was ignored and the prompt would wait forever, even with a tool open.
                    prompt_fut.cancel()
                    raise OpenCodeError(f"OpenCode did not stop after reaching the maximum turns ({self.spec.max_turns}).")
                if next_task is None:
                    next_task = asyncio.create_task(self.server.next())
                wait_seconds = NOTICE_CHECK_SECONDS
                if self._max_turns_deadline is not None:
                    wait_seconds = max(0.0, min(wait_seconds, self._max_turns_deadline - time.monotonic()))
                done, _ = await asyncio.wait(
                    {prompt_fut, next_task},
                    timeout=wait_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if next_task in done:
                    msg = next_task.result()
                    next_task = None
                    last_activity = time.monotonic()
                    if msg is None:
                        raise OpenCodeError(f"OpenCode exited during the turn\n{self.server.stderr()}".strip())
                    if "id" in msg:
                        await self._answer(msg)
                    else:
                        method, payload = msg.get("method", ""), msg.get("params") or {}
                        async for event in self._dispatch(method, payload):
                            yield event
                        upd = payload.get("update") if isinstance(payload, dict) else None
                        if isinstance(upd, dict) and upd.get("sessionUpdate") == "tool_call_update":
                            await self._deliver_notices()
                elif not prompt_fut.done():
                    await self._deliver_notices()
                    if not self.mapper.open_tools and time.monotonic() - last_activity > PROMPT_INACTIVITY_TIMEOUT:
                        raise OpenCodeError("OpenCode turn timed out waiting for a response.")
        finally:
            if next_task is not None and not next_task.done():
                next_task.cancel()
                with contextlib.suppress(BaseException):
                    await next_task

        drained: list[dict[str, Any] | None] = []
        if next_task is not None and next_task.done() and not next_task.cancelled() and next_task.exception() is None:
            drained.append(next_task.result())
        drained.extend(self.server.drain_nowait())
        for msg in drained:
            if msg is None:
                continue
            if "id" in msg:
                await self._answer(msg)
            else:
                async for event in self._dispatch(msg.get("method", ""), msg.get("params") or {}):
                    yield event

        resp = prompt_fut.result()
        yield ("_prompt_done", resp if isinstance(resp, dict) else {})

    async def run(self) -> AsyncIterator[RunEvent]:
        prompt = self.initial_prompt
        while True:
            started_ms = int(time.time() * 1000)
            resp: dict[str, Any] = {}
            try:
                async for item in self._run_prompt(prompt):
                    if isinstance(item, tuple) and item[0] == "_prompt_done":
                        resp = item[1]
                    else:
                        yield item  # type: ignore[misc]
            except OpenCodeError as exc:
                failure = classify_prompt_error(
                    exc,
                    time.time(),
                    data_home=self.data_home,
                    session_id=self.mapper.session_id,
                    started_ms=started_ms,
                )
                self.mapper._text_buf.clear()
                if failure.is_quota:
                    windows: list[LimitWindow] = []
                    complete = False
                    api_key = (self.spec.credentials.opencode_api_key or "").strip()
                    if api_key:
                        with contextlib.suppress(Exception):
                            status, fetched, is_complete = await asyncio.wait_for(fetch_go_usage_report(api_key, timeout=5), timeout=6)
                            if status == "ok" and any(w.status == "rejected" or w.utilization >= 1.0 for w in fetched):
                                windows = fetched
                                complete = is_complete
                    if windows:
                        yield LimitsEvent(windows=windows, complete=complete, covers=list(ALL_USAGE_WINDOWS) if complete else [])
                    else:
                        yield LimitsEvent(
                            windows=[
                                LimitWindow(
                                    name="opencode_go_five_hour",
                                    utilization=1.0,
                                    resets_at=failure.reset_at,
                                    status="rejected",
                                )
                            ]
                        )
                res = self.mapper.result(is_error=True, error=failure.message)
                yield res.model_copy(update={"num_turns": max(res.num_turns, self._turns_used)})
                return

            self.mapper.add_prompt_usage(resp.get("usage"))
            stop_reason = str(resp.get("stopReason") or "end_turn")

            if self._max_turns_hit:
                for event in self.mapper.flush_text():
                    yield event
                res = self.mapper.result(is_error=True, error=f"Reached maximum turns ({self.spec.max_turns})")
                yield res.model_copy(update={"num_turns": max(res.num_turns, self._turns_used)})
                return

            if stop_reason == "cancelled" and self.interrupted:
                for event in self.mapper.flush_text():
                    yield event
                if self._budget_exhausted():
                    self.interrupted = False
                    res = self.mapper.result(is_error=True, error=f"Reached maximum turns ({self.spec.max_turns})")
                    yield res.model_copy(update={"num_turns": max(res.num_turns, self._turns_used)})
                    return
                prompt = self._resume_prompt()
                continue

            # Clear any stale urgent-cancel flag if the prompt ended before cancellation took effect.
            self.interrupted = False

            if stop_reason == "refusal":
                self.mapper._text_buf.clear()
                res = self.mapper.result(is_error=True, error="OpenCode Go refused this turn.")
                yield res.model_copy(update={"num_turns": max(res.num_turns, self._turns_used)})
                return

            for event in self.mapper.flush_text():
                yield event

            if stop_reason == "cancelled":
                res = self.mapper.result(is_error=True, error="Turn cancelled")
                yield res.model_copy(update={"num_turns": max(res.num_turns, self._turns_used)})
                return

            if notices.pending(self.spec.run_id) and not self._budget_exhausted():
                prompt = "\n\n".join(notices.drain(self.spec.run_id))
                continue

            res = self.mapper.result()
            yield res.model_copy(update={"num_turns": max(res.num_turns, self._turns_used)})
            return


# ---------------------------------------------------------------------------
# Provider implementation
# ---------------------------------------------------------------------------


def _is_session_not_found(exc: OpenCodeError) -> bool:
    text = str(exc).lower()
    if "not found" in text or "no session" in text or "does not belong to cwd" in text:
        return True
    if exc.rpc_code in (-32002, -32602) and ("sessionid" in {k.lower() for k in exc.rpc_data} or "session" in text):
        return True
    return False


class OpenCodeGoProvider(Provider):
    name = NAME
    limits_complete = False  # limits_report() declares coverage only when all Go windows are present

    def __init__(self) -> None:
        self._models: tuple[float, list[ModelInfo]] | None = None
        self._efforts: list[str] = list(EFFORTS)
        self._plans: dict[str, tuple[float, str | None, float | None]] = {}

    def info(self) -> ProviderInfo:
        models = self._models[1] if self._models else MODELS
        return ProviderInfo(name=self.name, label="OpenCode Go", models=models, efforts=self._efforts)

    def skills_folder(self, spec: RunSpec, workspace: Path) -> Path | None:
        """OpenCode loads project skills from ``.opencode/skills``."""
        return workspace / ".opencode" / "skills" if spec.toolset == "full" else None

    async def catalog(self) -> ProviderInfo:
        """Return cached Go chat models; refresh from ``https://opencode.ai/zen/go/v1/models`` hourly."""
        if not self._models or time.monotonic() - self._models[0] > MODELS_TTL_SECONDS:
            try:
                models = await fetch_go_models()
                self._models = (time.monotonic(), models or MODELS)
            except Exception as exc:
                log.warning("Could not fetch OpenCode Go models: %s", exc)
                self._models = (
                    time.monotonic() - MODELS_TTL_SECONDS + 300,
                    self._models[1] if self._models else MODELS,
                )
        return self.info()

    async def _apply_session_options(
        self,
        server: AcpServer,
        session_id: str,
        config_options: list[dict[str, Any]],
        model: str,
        effort: str | None,
        toolset: str,
        *,
        current_model: str | None = None,
    ) -> list[dict[str, Any]]:
        # 1. Mode: "plan" for read-only turns if available, else "build".
        mode_opt = find_config_option(config_options, option_id="mode", category="mode")
        if mode_opt:
            offered_modes = {str(o.get("value") or "") for o in flatten_select_options(mode_opt)}
            want_mode = "plan" if toolset == "read" and "plan" in offered_modes else ("build" if "build" in offered_modes else None)
            if want_mode and mode_opt.get("currentValue") != want_mode:
                with contextlib.suppress(OpenCodeError):
                    res = await server.set_config_option(session_id, str(mode_opt["id"]), want_mode)
                    if isinstance(res.get("configOptions"), list):
                        config_options = res["configOptions"]

        # 2. Model: always select opencode-go/<model_id> unless caller already passed provider/model.
        want_model = acp_model_id(model)
        model_opt = find_config_option(config_options, option_id="model", category="model")
        if want_model and (not model_opt or model_opt.get("currentValue") != want_model):
            if model_opt:
                res = await server.set_config_option(session_id, str(model_opt["id"]), want_model)
                if isinstance(res.get("configOptions"), list):
                    config_options = res["configOptions"]
            elif (current_model or "").strip() != want_model:
                await server.request("session/set_model", {"sessionId": session_id, "modelId": want_model})

        # 3. Effort (re-read after model switch because effort variants depend on the selected model).
        if discovered := efforts_from_options(config_options):
            self._efforts = merge_efforts(self._efforts, discovered)
        effort_opt = find_config_option(config_options, option_id="effort", category="thought_level")
        level = match_effort(effort, effort_opt)
        if level and effort_opt and effort_opt.get("currentValue") != level:
            try:
                res = await server.set_config_option(session_id, str(effort_opt["id"]), level)
                if isinstance(res.get("configOptions"), list):
                    config_options = res["configOptions"]
            except OpenCodeError as exc:
                if exc.rpc_code != -32602:
                    raise
                log.debug("OpenCode rejected effort level %s for %s", level, want_model)

        return config_options

    async def _open_or_resume(
        self,
        server: AcpServer,
        spec: RunSpec,
        workspace: Path,
        mcp_servers: list[dict[str, Any]],
    ) -> tuple[str, dict[str, Any]]:
        base_params: dict[str, Any] = {"cwd": str(workspace), "mcpServers": mcp_servers}
        if spec.resume_session_id:
            method = "session/resume" if server.supports_resume else "session/load"
            try:
                opened = await server.request(
                    method,
                    {"sessionId": spec.resume_session_id, **base_params},
                    timeout=STARTUP_TIMEOUT,
                )
            except OpenCodeError as exc:
                if _is_session_not_found(exc):
                    raise OpenCodeError(f"OpenCode session not found: {spec.resume_session_id}") from exc
                raise
            if method == "session/load":
                # session/load replays prior session history notifications; drop them before starting the turn.
                server.drain_nowait()
            opened_dict = opened if isinstance(opened, dict) else {}
            session_id = str(opened_dict.get("sessionId") or spec.resume_session_id)
            return session_id, opened_dict

        opened = await server.request("session/new", base_params, timeout=STARTUP_TIMEOUT)
        opened_dict = opened if isinstance(opened, dict) else {}
        session_id = str(opened_dict.get("sessionId") or "")
        if not session_id:
            raise OpenCodeError("OpenCode did not return a session ID.")
        return session_id, opened_dict

    async def run(self, spec: RunSpec, bridge: ToolBridge) -> AsyncIterator[RunEvent]:
        bridge_file = BRIDGE_DIR / f"{uuid.uuid4().hex}.json"
        env = {**tool_env(spec.credentials), **spec.env}
        data_home = SHARED_HOME / "data"
        state_home = SHARED_HOME / "state"
        ask_all = spec.toolset in ("read", "none")
        server: AcpServer | None = None

        try:
            write_bridge_file(bridge_file, spec.bridge, bridge.workspace)
            with CONFIG_DIRS.take(config_key(spec.system_prompt, spec.toolset)) as config_dir:
                instructions_file = prepare_config_dir(config_dir, spec.system_prompt)
                server = AcpServer(
                    spec.credentials,
                    config_dir=config_dir,
                    data_home=data_home,
                    state_home=state_home,
                    instructions_file=instructions_file,
                    ask_all_permissions=ask_all,
                    env=env,
                    cwd=bridge.workspace,
                )
                async with server:
                    mcp_servers = mcp_servers_config(spec, bridge_file, allow_sse=server.supports_sse_mcp)
                    session_id, opened = await self._open_or_resume(server, spec, bridge.workspace, mcp_servers)

                    if not self._models and (discovered_models := models_from_setup(opened)):
                        self._models = (time.monotonic(), discovered_models)
                    config_options = list(opened.get("configOptions") or [])
                    current_model = (opened.get("models") or {}).get("currentModelId") if isinstance(opened.get("models"), dict) else None
                    await self._apply_session_options(
                        server,
                        session_id,
                        config_options,
                        spec.model,
                        spec.effort,
                        spec.toolset,
                        current_model=current_model,
                    )

                    servers = [MCP_SERVER_NAME, *[s.name for s in spec.mcp_servers if s.name != MCP_SERVER_NAME]]
                    mapper = EventMapper(session_id, servers=servers)
                    yield SessionEvent(session_id=session_id)

                    result_event: ResultEvent | None = None
                    async for event in TurnRunner(server, mapper, spec, spec.prompt, data_home=data_home).run():
                        if event.type == "result":
                            result_event = event
                        else:
                            yield event

                    if result_event and not result_event.is_error:
                        with contextlib.suppress(Exception):
                            windows, covers = await asyncio.wait_for(self.limits_report(spec.credentials), timeout=8)
                            if windows:
                                is_complete = len(covers) == len(ALL_USAGE_WINDOWS)
                                yield LimitsEvent(windows=windows, complete=is_complete, covers=covers)
                    if result_event is not None:
                        yield result_event
        except (OpenCodeError, TimeoutError) as exc:
            stderr = server.stderr() if server is not None else ""
            raise RuntimeError(f"{exc}\n{stderr}".strip()) from exc
        finally:
            bridge_file.unlink(missing_ok=True)

    async def complete(self, spec: CompletionSpec) -> CompletionResult:
        return await self._complete(spec)

    async def check(self, spec: CompletionSpec) -> CheckResult:
        fast = spec.model_copy(update={"system_prompt": "", "prompt": "Reply with OK.", "effort": spec.effort or "minimal"})
        try:
            result = await self._complete(fast, timeout=45)
            return CheckResult(ok=True, detail=f"{fast.model}: {result.text.strip()[:80]}")
        except Exception as exc:
            return CheckResult(ok=False, detail=str(exc)[:500])

    async def _complete(self, spec: CompletionSpec, *, timeout: float = 180) -> CompletionResult:
        with tempfile.TemporaryDirectory(prefix="plainboard-opencode-complete-") as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "cwd"
            cwd.mkdir()
            config_dir = tmp_path / "config"
            data_home = tmp_path / "data"
            state_home = tmp_path / "state"
            instructions_file = prepare_config_dir(config_dir, spec.system_prompt)
            server = AcpServer(
                spec.credentials,
                config_dir=config_dir,
                data_home=data_home,
                state_home=state_home,
                instructions_file=instructions_file,
                ask_all_permissions=True,
                cwd=cwd,
            )
            session_id: str | None = None
            try:
                async with server:
                    opened = await server.request("session/new", {"cwd": str(cwd), "mcpServers": []}, timeout=STARTUP_TIMEOUT)
                    opened_dict = opened if isinstance(opened, dict) else {}
                    session_id = str(opened_dict.get("sessionId") or "")
                    if not session_id:
                        raise OpenCodeError("OpenCode did not return a session ID.")
                    config_options = list(opened_dict.get("configOptions") or [])
                    current_model = (opened_dict.get("models") or {}).get("currentModelId") if isinstance(opened_dict.get("models"), dict) else None
                    await self._apply_session_options(
                        server,
                        session_id,
                        config_options,
                        spec.model,
                        spec.effort,
                        "none",
                        current_model=current_model,
                    )

                    prompt_text = (
                        "Use only the input below. Do not use tools, read or write files, run commands, or ask questions.\n\n"
                        + spec.prompt
                    )
                    mapper = EventMapper(session_id)
                    started_ms = int(time.time() * 1000)
                    prompt_fut = server.start_request(
                        "session/prompt",
                        {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                    )
                    prompt_fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                    deadline = time.monotonic() + timeout
                    next_task: asyncio.Task[dict[str, Any] | None] | None = None
                    try:
                        while not prompt_fut.done():
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise OpenCodeError("OpenCode completion timed out.")
                            if next_task is None:
                                next_task = asyncio.create_task(server.next())
                            done, _ = await asyncio.wait(
                                {prompt_fut, next_task},
                                timeout=remaining,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if not done:
                                raise OpenCodeError("OpenCode completion timed out.")
                            if next_task in done:
                                msg = next_task.result()
                                next_task = None
                                if msg is None:
                                    raise OpenCodeError("OpenCode exited during completion.")
                                if "id" in msg:
                                    await answer_server_request(server, msg, deny_all=True)
                                else:
                                    mapper.map(msg.get("method", ""), msg.get("params") or {})
                    finally:
                        if next_task is not None and not next_task.done():
                            next_task.cancel()
                            with contextlib.suppress(BaseException):
                                await next_task

                    drained: list[dict[str, Any] | None] = []
                    if next_task is not None and next_task.done() and not next_task.cancelled() and next_task.exception() is None:
                        drained.append(next_task.result())
                    drained.extend(server.drain_nowait())
                    for msg in drained:
                        if msg and "id" not in msg:
                            mapper.map(msg.get("method", ""), msg.get("params") or {})
                    try:
                        resp = prompt_fut.result()
                    except OpenCodeError as exc:
                        failure = classify_prompt_error(exc, time.time(), data_home=data_home, session_id=session_id, started_ms=started_ms)
                        raise OpenCodeError(failure.message) from exc
                    resp_dict = resp if isinstance(resp, dict) else {}
                    stop_reason = str(resp_dict.get("stopReason") or "end_turn")
                    if stop_reason == "refusal":
                        raise OpenCodeError("OpenCode Go refused the completion request.")
                    if stop_reason == "cancelled":
                        raise OpenCodeError("OpenCode Go completion was cancelled.")
                    mapper.add_prompt_usage(resp_dict.get("usage"))
                    mapper.flush_text()
                    if server.supports_delete and session_id:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(server.request("session/delete", {"sessionId": session_id}, timeout=5), timeout=5)
            except (OpenCodeError, TimeoutError) as exc:
                raise RuntimeError(f"{exc}\n{server.stderr()}".strip()) from exc
        return CompletionResult(
            text=(mapper.last_text or "").strip(),
            input_tokens=mapper.input_tokens + mapper.cache_read_tokens,
            output_tokens=mapper.output_tokens,
        )

    async def limits(self, credentials: Credentials) -> list[LimitWindow]:
        return (await self.limits_report(credentials))[0]

    async def limits_report(self, credentials: Credentials) -> tuple[list[LimitWindow], list[str]]:
        api_key = (credentials.opencode_api_key or "").strip()
        if not api_key:
            return [], []
        status, windows, complete = await fetch_go_usage_report(api_key)
        if status == "ok" and windows:
            self._plans[_key_digest(api_key)] = (time.time(), "OpenCode Go", 1.0)
            return windows, list(ALL_USAGE_WINDOWS) if complete else []
        return [], []

    async def plan(self, credentials: Credentials) -> tuple[str | None, float | None]:
        api_key = (credentials.opencode_api_key or "").strip()
        if not api_key:
            return None, None
        cache_key = _key_digest(api_key)
        cached = self._plans.get(cache_key)
        if cached and time.time() - cached[0] < PLAN_KEEP_SECONDS:
            return cached[1], cached[2]
        status, windows, _complete = await fetch_go_usage_report(api_key)
        if status == "ok" and windows:
            self._plans[cache_key] = (time.time(), "OpenCode Go", 1.0)
            return "OpenCode Go", 1.0
        return (cached[1], cached[2]) if cached else (None, None)
        return (cached[1], cached[2]) if cached else (None, None)
