import asyncio
import json
import sqlite3
import sys
import textwrap
from pathlib import Path

import httpx
import pytest
from plainboard_protocol import CompletionSpec, Credentials, LimitWindow, McpServerSpec, RunSpec, ToolDef

from plainboard_runner import notices, opencode_cli
from plainboard_runner.providers import opencode_go
from plainboard_runner.providers.opencode_go import (
    ALL_USAGE_WINDOWS,
    EventMapper,
    OpenCodeError,
    OpenCodeGoProvider,
    TurnRunner,
    acp_model_id,
    answer_server_request,
    bound_command_line,
    bound_output_tail,
    build_env,
    classify_prompt_error,
    config_key,
    efforts_from_options,
    fetch_go_usage,
    guess_tier,
    match_effort,
    mcp_servers_config,
    models_from_setup,
    normalize_mcp_tool_name,
    parse_go_models_payload,
    parse_timestamp,
    parse_usage_report,
    parse_usage_windows,
    prepare_config_dir,
    read_sqlite_prompt_failure,
    readable_error_message,
)
from plainboard_runner.tool_bridge import ToolBridge

TOOL = ToolDef(name="create_ticket", description="Create a ticket.", input_schema={"type": "object", "properties": {"title": {"type": "string"}}})


def spec(**overrides) -> RunSpec:
    data = {
        "run_id": "oc1",
        "provider": "opencode_go",
        "model": "glm-5.3",
        "system_prompt": "You are a test agent.",
        "prompt": "Do it.",
        "workspace": {"path": "/workspaces/p/a"},
        "credentials": {"opencode_auth_mode": "go_key", "opencode_api_key": "oc-test-key"},
        "bridge": {"base_url": "http://app", "run_id": "oc1", "run_token": "t", "tools": [TOOL.model_dump()]},
    }
    return RunSpec.model_validate({**data, **overrides})


def test_environment_isolation_and_config_dir(tmp_path):
    cfg = tmp_path / "cfg"
    data_home = tmp_path / "data"
    state_home = tmp_path / "state"
    agents_md = prepare_config_dir(cfg, "Follow the rules.")
    assert agents_md == cfg / "AGENTS.md" and agents_md.read_text(encoding="utf-8") == "Follow the rules."

    base_env = {
        "PATH": "/usr/bin",
        "OPENCODE_API_KEY": "leaked-oc",
        "OPENCODE_AUTH_CONTENT": '{"opencode-go":{"type":"api","key":"leaked"}}',
        "OPENCODE_CONFIG_DIR": "/leaked/cfg",
        "OPENCODE_CONFIG_CONTENT": '{"share":"manual"}',
        "OPENCODE_DB": "/leaked/db",
        "ANTHROPIC_API_KEY": "leaked-anth",
        "OPENAI_API_KEY": "leaked-oai",
        "ORCA_OPENCODE_CONFIG_DIR": "/leaked/orca",
        "DISPLAY": ":0",
        "CUSTOM_VAR": "keep-me",
    }
    env = build_env(
        Credentials(opencode_auth_mode="go_key", opencode_api_key="oc-live-key"),
        base_env,
        config_dir=cfg,
        data_home=data_home,
        state_home=state_home,
        instructions_file=agents_md,
        ask_all_permissions=True,
    )
    assert env["OPENCODE_API_KEY"] == "oc-live-key"
    assert json.loads(env["OPENCODE_AUTH_CONTENT"]) == {"opencode-go": {"type": "api", "key": "oc-live-key"}}
    assert env["OPENCODE_CONFIG_DIR"] == str(cfg)
    assert env["XDG_DATA_HOME"] == str(data_home)
    assert env["XDG_STATE_HOME"] == str(state_home)
    assert env["OPENCODE_CLIENT"] == "acp"
    assert env["OPENCODE_DISABLE_AUTOUPDATE"] == "true"
    assert env["OPENCODE_ENABLE_QUESTION_TOOL"] == "false"
    assert env["CUSTOM_VAR"] == "keep-me"
    for leaked in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENCODE_DB", "ORCA_OPENCODE_CONFIG_DIR", "DISPLAY"):
        assert leaked not in env

    inline = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert inline["autoupdate"] is False and inline["share"] == "disabled"
    assert inline["instructions"] == [str(agents_md)]
    assert inline["permission"] == {"*": "ask"}

    with pytest.raises(OpenCodeError):
        build_env(Credentials(opencode_auth_mode="go_key"), base_env, config_dir=cfg, data_home=data_home, state_home=state_home)

    # require_api_key=False allows CLI try_out without an account key
    probe_env = build_env(
        Credentials(opencode_auth_mode="go_key"),
        base_env,
        config_dir=cfg,
        data_home=data_home,
        state_home=state_home,
        require_api_key=False,
    )
    assert "OPENCODE_API_KEY" not in probe_env and "OPENCODE_AUTH_CONTENT" not in probe_env


def test_deterministic_config_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_go.signins, "ROOT", tmp_path / "private")
    key = config_key("Stable prompt", "full")
    with opencode_go.CONFIG_DIRS.take(key) as first:
        assert first.name == f"opencode-{key}"
        with opencode_go.CONFIG_DIRS.take(key) as second:
            assert second.name == f"opencode-{key}-1"
        assert not second.exists()
    assert not first.exists()
    with opencode_go.CONFIG_DIRS.take(key) as third:
        assert third == first  # cache-stable path across turns


def test_models_catalog_tiers_and_efforts():
    payload = {
        "object": "list",
        "data": [
            {"id": "deepseek-v4-pro", "type": "chat", "name": "DeepSeek V4 Pro"},
            {"id": "minimax-m3", "type": "chat", "name": "MiniMax-M3"},
            {"id": "glm-5.3-flash", "type": "chat", "name": "GLM-5.3-Flash"},
            {"id": "qwen4-max", "type": "chat", "name": "Qwen4 Max"},
            {"id": "kimi-k2.7-code", "type": "chat", "name": "Kimi K2.7 Code"},
            {"id": "old-model", "type": "chat", "status": "deprecated"},
            {"id": "text-embedding-3-small", "type": "embedding"},
            {"id": "jev-1.14", "type": "decision"},
        ],
    }
    models = parse_go_models_payload(payload)
    assert [(m.id, m.tier) for m in models] == [
        ("deepseek-v4-pro", "xlarge"),
        ("minimax-m3", "medium"),
        ("glm-5.3-flash", "small"),
        ("qwen4-max", "xlarge"),
        ("kimi-k2.7-code", "large"),
    ]
    # Word-boundary tier matching: "minimax" must not match "mini" or "max".
    assert guess_tier("minimax-m3") == "medium"
    assert guess_tier("minimax-m3.1-flash") == "small"
    assert guess_tier("opencode-go/qwen3.8-max") == "xlarge"
    assert acp_model_id("glm-5.3") == "opencode-go/glm-5.3"
    assert acp_model_id("opencode-go/glm-5.3") == "opencode-go/glm-5.3"

    setup = {
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "type": "select",
                "currentValue": "opencode-go/glm-5.3",
                "options": [
                    {"value": "opencode-go/glm-5.3", "name": "OpenCode Go / GLM-5.3"},
                    {"value": "opencode-go/new-fast-model", "name": "OpenCode Go / New Fast"},
                    {"value": "opencode/big-pickle", "name": "OpenCode / Big Pickle"},  # non-Go filtered out
                ],
            },
            {
                "id": "effort",
                "category": "thought_level",
                "type": "select",
                "currentValue": "default",
                "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "default"}],
            },
        ]
    }
    setup_models = models_from_setup(setup)
    assert [(m.id, m.label, m.tier) for m in setup_models] == [
        ("glm-5.3", "GLM-5.3", "large"),
        ("new-fast-model", "New Fast", "small"),
    ]
    assert efforts_from_options(setup["configOptions"]) == ["low", "medium", "high"]
    effort_opt = setup["configOptions"][1]
    assert match_effort("high", effort_opt) == "high"
    assert match_effort("max", effort_opt) == "high"
    assert match_effort("minimal", effort_opt) == "low"

    provider = OpenCodeGoProvider()
    assert provider.skills_folder(spec(toolset="full"), Path("/ws")) == Path("/ws/.opencode/skills")
    assert provider.skills_folder(spec(toolset="board"), Path("/ws")) is None
    assert provider.skills_folder(spec(toolset="read"), Path("/ws")) is None


def test_usage_windows_and_http_probe(monkeypatch):
    windows, complete = parse_usage_report(
        {
            "usage": {
                "rolling": {"percent": 24.5, "resetsAt": "2026-11-28T23:00:00Z"},
                "weekly": {"percent": 100.0, "resetsAt": "2026-12-03T00:00:00Z"},
                "monthly": {"percent": 120.0, "resetsAt": 1_900_000_000_000},
            }
        }
    )
    assert complete is True
    assert [w.name for w in windows] == ["opencode_go_five_hour", "opencode_go_seven_day", "opencode_go_monthly"]
    assert windows[0].utilization == 0.245 and windows[0].status is None and windows[0].resets_at == parse_timestamp("2026-11-28T23:00:00Z")
    assert windows[1].utilization == 1.0 and windows[1].status == "rejected"
    assert windows[2].utilization == 1.0 and windows[2].resets_at == 1_900_000_000  # ms -> s, clamped to 1.0

    # Below-limit values (99.996%, 24999/25000) must never round up to 1.0 or be marked rejected.
    near_full, near_complete = parse_usage_report(
        {
            "usage": {
                "rolling": {"percent": 99.996, "resetsAt": "2026-11-28T23:00:00Z"},
                "weekly": {"percent": 50.0, "resetsAt": "2026-12-03T00:00:00Z"},
            }
        }
    )
    assert near_complete is False  # monthly window omitted -> partial report
    assert near_full[0].utilization == 0.9999 and near_full[0].status is None

    # Micro-cents fallback shape (partial + near-full boundary)
    micro, micro_complete = parse_usage_report(
        {
            "access": {
                "meters": {
                    "fiveHour": {"usedMicroCents": "24999", "limitMicroCents": "25000", "resetsAt": "2026-11-28T23:00:00Z"},
                    "week": {"usedMicroCents": 25000, "limitMicroCents": 25000},
                }
            }
        }
    )
    assert micro_complete is False
    assert [(w.name, w.utilization, w.status) for w in micro] == [
        ("opencode_go_five_hour", 0.9999, None),
        ("opencode_go_seven_day", 1.0, "rejected"),
    ]
    assert parse_usage_windows({"usage": {"rolling": {"percent": True}}}) == []


async def test_fetch_go_usage_outcomes_and_retry(monkeypatch):
    calls: list[dict] = []
    responses: list[object] = [
        httpx.ConnectError("brief blip"),
        httpx.Response(
            200,
            json={
                "usage": {
                    "rolling": {"percent": 10, "resetsAt": "2026-11-28T23:00:00Z"},
                    "weekly": {"percent": 20, "resetsAt": "2026-12-03T00:00:00Z"},
                    "monthly": {"percent": 30, "resetsAt": "2026-12-28T00:00:00Z"},
                }
            },
        ),
        httpx.Response(401, json={"error": {"type": "AuthError", "message": "Invalid key"}}),
        httpx.Response(403, json={"error": {"type": "EntitlementError", "message": "No Go plan"}}),
        httpx.Response(200, text="<html>Sign in</html>", headers={"content-type": "text/html"}),
    ]

    class FakeClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def get(self, url, headers=None):
            calls.append({"url": url, "headers": headers})
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    monkeypatch.setattr(opencode_go.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(opencode_go, "USAGE_RETRY_DELAY_SECONDS", 0)

    status, windows = await fetch_go_usage("oc-secret")
    assert status == "ok" and len(windows) == 3
    assert calls[0]["headers"]["Authorization"] == "Bearer oc-secret"
    assert calls[0]["headers"]["User-Agent"] == opencode_go.HTTP_USER_AGENT
    assert len(calls) == 2  # retried once on transient transport error

    assert await fetch_go_usage("bad") == ("unauthorized", [])
    assert await fetch_go_usage("zen-only") == ("no_subscription", [])
    assert await fetch_go_usage("html-redirect") == ("unauthorized", [])


def test_mcp_servers_config_formats_stdio_http_and_skips_sse(tmp_path):
    run = spec(
        mcp_servers=[
            McpServerSpec(name="docs", transport="http", url="https://docs.example/mcp", headers={"X-Key": "1"}),
            McpServerSpec(name="cleartext", transport="http", url="http://docs.example/mcp", headers={"Authorization": "Bearer secret"}),
            McpServerSpec(name="malformed", transport="http", url="https://[broken"),
            McpServerSpec(name="local_open", transport="http", url="http://localhost:9000/mcp"),
            McpServerSpec(name="events", transport="sse", url="https://events.example/sse", headers={"Auth": "b"}),
            McpServerSpec(name="fs", transport="stdio", command="npx", args=["fs"], env={"FOO": "bar"}),
        ]
    )
    default = mcp_servers_config(run, tmp_path / "bridge.json")
    by_name = {s["name"]: s for s in default}
    assert "type" not in by_name["plainboard"]
    assert by_name["plainboard"]["args"] == ["-m", "plainboard_runner.mcp_stdio"]
    assert by_name["docs"] == {"type": "http", "name": "docs", "url": "https://docs.example/mcp", "headers": [{"name": "X-Key", "value": "1"}]}
    assert by_name["local_open"] == {"type": "http", "name": "local_open", "url": "http://localhost:9000/mcp", "headers": []}
    assert "cleartext" not in by_name  # headers over http:// refused
    assert "malformed" not in by_name
    assert by_name["fs"] == {"name": "fs", "command": "npx", "args": ["fs"], "env": [{"name": "FOO", "value": "bar"}]}
    assert "events" not in by_name  # SSE skipped when server does not advertise sse: true

    with_sse = mcp_servers_config(run, tmp_path / "bridge.json", allow_sse=True)
    assert any(s["name"] == "events" and s["type"] == "sse" for s in with_sse)


def test_event_mapper_opencode_tools_nonzero_exit_compaction_and_usage():
    mapper = EventMapper("s1", servers=["plainboard", "docs"])
    events = []
    long_cmd = "pytest " + ("a" * 9000) + " --tail"
    for params in [
        {"sessionId": "s1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Running "}}},
        {"sessionId": "s1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "tests."}}},
        # OpenCode 2 shell: pending has only cwd, in_progress populates command, completed with metadata.exit=2 -> is_error=True!
        {"sessionId": "s1", "update": {"sessionUpdate": "tool_call", "toolCallId": "c1", "name": "shell", "title": "shell", "kind": "execute", "status": "pending", "rawInput": {"cwd": "/ws"}}},
        {"sessionId": "s1", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "in_progress", "kind": "execute", "title": long_cmd, "rawInput": {"command": long_cmd, "cwd": "/ws"}}},
        {"sessionId": "s1", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed", "content": [{"type": "content", "content": {"type": "text", "text": "1 failed"}}], "rawOutput": {"metadata": {"exit": 2, "status": "completed"}}}},
        # MCP tool call named <server>_<tool>
        {"sessionId": "s1", "update": {"sessionUpdate": "tool_call", "toolCallId": "m1", "name": "plainboard_create_ticket", "title": "plainboard_create_ticket", "kind": "other", "status": "in_progress", "rawInput": {"title": "Fix bug"}}},
        {"sessionId": "s1", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "m1", "status": "completed", "content": [{"type": "content", "content": {"type": "text", "text": "#7"}}]}},
        # Read tool with filePath (OpenCode 1/2)
        {"sessionId": "s1", "update": {"sessionUpdate": "tool_call", "toolCallId": "r1", "name": "read", "title": "read", "kind": "read", "status": "pending", "rawInput": {}}},
        {"sessionId": "s1", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "r1", "status": "in_progress", "kind": "read", "rawInput": {"filePath": "/ws/README.md"}}},
        {"sessionId": "s1", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "r1", "status": "completed", "content": [{"type": "content", "content": {"type": "text", "text": "hello"}}]}},
        # Usage & compaction via opencode/compaction meta
        {"sessionId": "s1", "update": {"sessionUpdate": "usage_update", "used": 11941, "size": 200000}},
        {"sessionId": "s1", "update": {"sessionUpdate": "session_info_update", "_meta": {"opencode/compaction": {"status": "completed", "messageId": "m1", "reason": "manual"}}}},
        # Other session ignored
        {"sessionId": "other", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "nope"}}},
    ]:
        events.extend(mapper.map("session/update", params))

    assert [e.type for e in events] == [
        "text_delta",
        "text_delta",
        "assistant_text",
        "tool_use",
        "tool_result",
        "tool_use",
        "tool_result",
        "tool_use",
        "tool_result",
        "usage",
        "compaction",
    ]
    assert events[2].text == "Running tests."
    assert events[3].name == "Bash" and events[3].input["command"].startswith("pytest aaaa") and events[3].input["command"].endswith("[Command truncated]")
    assert events[4].is_error is True and "[exit code 2]" in events[4].content and "1 failed" in events[4].content
    assert events[5].name == "mcp__plainboard__create_ticket" and events[5].input == {"title": "Fix bug"}
    assert events[6].content == "#7" and not events[6].is_error
    assert events[7].name == "Read" and events[7].input == {"file_path": "/ws/README.md"}
    assert events[9].context_tokens == 11941
    assert events[10].tokens_before == 11941

    # OpenCode 2 token accounting: outputTokens (31) + thoughtTokens (30) = 61
    mapper.add_prompt_usage({"inputTokens": 7667, "outputTokens": 31, "thoughtTokens": 30, "cachedReadTokens": 16128, "cachedWriteTokens": 40})
    res = mapper.result()
    assert (res.input_tokens, res.cache_read_tokens, res.cache_creation_tokens, res.output_tokens) == (7667, 16128, 40, 61)
    assert normalize_mcp_tool_name("docs_search", ["plainboard", "docs"]) == "mcp__docs__search"
    assert bound_output_tail("x" * 200, limit=50).startswith("[Earlier output truncated]")
    assert bound_command_line("echo " + "z" * 100, limit=20).startswith("echo zzz")


def test_error_classification_and_sqlite_fallback(tmp_path):
    now = 1_700_000_000.0
    # Go limit error
    f_quota = classify_prompt_error(
        OpenCodeError("Rate limit exceeded", rpc_code=-32603, rpc_data={"errorName": "provider.go-limit", "status": 429, "retryAfterMs": 60_000}),
        now,
    )
    assert f_quota.is_quota and f_quota.reset_at == int(now + 60)

    # Billing / 402 is NOT treated as a resettable quota window
    f_bill = classify_prompt_error(
        OpenCodeError("Insufficient balance", rpc_code=-32603, rpc_data={"errorName": "provider.quota", "status": 402}),
        now,
    )
    assert not f_bill.is_quota

    # Auth error
    f_auth = classify_prompt_error(OpenCodeError("provider authentication required", rpc_code=-32000), now)
    assert f_auth.is_auth and "API key" in f_auth.message

    # <none> error message formatting
    assert readable_error_message("<none>", status=502, body="<html><title>Bad Gateway</title></html>") == "Bad Gateway (HTTP 502)."
    assert readable_error_message("<none>", status=503) == "OpenCode Go failed the request (HTTP 503)."

    # SQLite fallback when ACP error lacks errorName
    db_path = tmp_path / "opencode" / "opencode.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, seq INTEGER, type TEXT, data TEXT, time_created INTEGER)")
    started_ms = int((now - 2) * 1000)
    conn.execute("INSERT INTO session_message VALUES ('u1', 's1', 1, 'user', '{}', ?)", (started_ms,))
    conn.execute(
        "INSERT INTO session_message VALUES ('a1', 's1', 2, 'assistant', ?, ?)",
        (json.dumps({"error": {"type": "provider.rate-limit", "message": "Too many requests", "status": 429, "retryAfterMs": 120000}}), int(now * 1000)),
    )
    conn.commit()
    conn.close()
    assert read_sqlite_prompt_failure(tmp_path, "s1", started_ms, int(now * 1000))["errorName"] == "provider.rate-limit"
    f_db = classify_prompt_error(OpenCodeError("Internal error", rpc_code=-32603), now, data_home=tmp_path, session_id="s1", started_ms=started_ms)
    assert f_db.is_quota and f_db.reset_at == int(now + 120) and "Too many requests" in f_db.message


class FakeAcpServer:
    def __init__(self, script: list, prompt_results: list, *, supports_steering: bool = True, steering_outcomes: list | None = None) -> None:
        self.script = list(script)
        self.prompt_results = list(prompt_results)
        self.supports_steering = supports_steering
        self.steering_outcomes = list(steering_outcomes or [])
        self.requests: list[tuple[str, dict]] = []
        self.notifications: list[tuple[str, dict]] = []
        self.responses: list[tuple] = []
        self._active_prompt: asyncio.Future | None = None

    def _finish_active(self) -> None:
        if self._active_prompt and not self._active_prompt.done():
            outcome = self.prompt_results.pop(0)
            if isinstance(outcome, Exception):
                self._active_prompt.set_exception(outcome)
            else:
                self._active_prompt.set_result(outcome)

    def start_request(self, method: str, params: dict | None = None) -> asyncio.Future:
        self.requests.append((method, params or {}))
        fut = asyncio.get_running_loop().create_future()
        if method == "session/prompt":
            self._active_prompt = fut
        else:
            fut.set_result({})
        return fut

    async def request(self, method: str, params: dict | None = None, timeout: float = 30):
        self.requests.append((method, params or {}))
        if method == "_session/steering":
            return self.steering_outcomes.pop(0) if self.steering_outcomes else {"outcome": "steered"}
        return {}

    async def notify(self, method: str, params: dict | None = None) -> None:
        self.notifications.append((method, params or {}))
        if method == "session/cancel":
            self._finish_active()

    async def respond(self, request_id, result=None, error=None, code=-32601) -> None:
        self.responses.append((request_id, result, error))

    async def next(self, timeout=None):
        await asyncio.sleep(0)
        if not self.script:
            self._finish_active()
            await asyncio.sleep(10)
            return None
        step = self.script.pop(0)
        if callable(step):
            step = step()
        if step == "finish_prompt":
            self._finish_active()
            await asyncio.sleep(10)
            return None
        if step == "wait":
            await asyncio.sleep(0.03)
            return await self.next()
        return step

    def drain_nowait(self) -> list:
        return []

    def stderr(self) -> str:
        return ""


async def test_permissions_steering_urgent_interrupt_and_quota(monkeypatch):
    notices.drain("oc1")
    monkeypatch.setattr(opencode_go, "NOTICE_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(opencode_go, "NOTICE_GRACE_SECONDS", 0)

    # 1. Permission rules across full / read / none / deny_all + elicitation decline
    srv = FakeAcpServer([], [])
    opts = [
        {"optionId": "once", "kind": "allow_once"},
        {"optionId": "always", "kind": "allow_always"},
        {"optionId": "reject", "kind": "reject_once"},
    ]
    await answer_server_request(srv, {"id": 1, "method": "session/request_permission", "params": {"toolCall": {"name": "shell", "kind": "execute", "rawInput": {"command": "rm -rf /tmp/x"}}, "options": opts}}, toolset="full")
    await answer_server_request(srv, {"id": 2, "method": "session/request_permission", "params": {"toolCall": {"name": "shell", "kind": "execute", "rawInput": {"command": "git status"}}, "options": opts}}, toolset="read")
    await answer_server_request(srv, {"id": 3, "method": "session/request_permission", "params": {"toolCall": {"name": "shell", "kind": "execute", "rawInput": {"command": "rm -rf /tmp/x"}}, "options": opts}}, toolset="read")
    await answer_server_request(srv, {"id": 4, "method": "session/request_permission", "params": {"toolCall": {"name": "plainboard_create_ticket", "kind": "other"}, "options": opts}}, toolset="none")
    await answer_server_request(srv, {"id": 5, "method": "session/request_permission", "params": {"toolCall": {"name": "read", "kind": "read"}, "options": opts}}, toolset="none")
    await answer_server_request(srv, {"id": 6, "method": "session/request_permission", "params": {"toolCall": {"name": "plainboard_create_ticket", "kind": "other"}, "options": opts}}, deny_all=True)
    await answer_server_request(srv, {"id": 7, "method": "elicitation/create", "params": {}})
    assert srv.responses == [
        (1, {"outcome": {"outcome": "selected", "optionId": "always"}}, None),
        (2, {"outcome": {"outcome": "selected", "optionId": "once"}}, None),
        (3, {"outcome": {"outcome": "selected", "optionId": "reject"}}, None),
        (4, {"outcome": {"outcome": "selected", "optionId": "once"}}, None),
        (5, {"outcome": {"outcome": "selected", "optionId": "reject"}}, None),
        (6, {"outcome": {"outcome": "selected", "optionId": "reject"}}, None),
        (7, {"action": "decline"}, None),
    ]

    # 2. Mid-turn _session/steering when no tool is open; promptRequired falls back to follow-up prompt
    steer_srv = FakeAcpServer(
        script=[
            lambda: notices.push("oc1", "Also check lint") or "wait",
            "finish_prompt",
            {"method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Lint checked."}}}},
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "end_turn"}, {"stopReason": "end_turn", "usage": {"inputTokens": 20, "outputTokens": 5}}],
        supports_steering=True,
        steering_outcomes=[{"outcome": "promptRequired"}],
    )
    events = [e async for e in TurnRunner(steer_srv, EventMapper("s1"), spec(), "Start").run()]
    assert any(m == "_session/steering" for m, _ in steer_srv.requests)
    prompts = [p["prompt"][0]["text"] for m, p in steer_srv.requests if m == "session/prompt"]
    assert prompts == ["Start", "Also check lint"]
    assert events[-1].type == "result" and events[-1].text == "Lint checked."

    # 3. Urgent notice cancels a long tool call and resumes the turn
    urgent_srv = FakeAcpServer(
        script=[
            {"method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": "tool_call", "toolCallId": "c1", "name": "shell", "kind": "execute", "status": "in_progress", "rawInput": {"command": "sleep 999"}}}},
            lambda: notices.push("oc1", "Stop now", urgent=True) or "wait",
            {"method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Stopped cleanly."}}}},
            "finish_prompt",
        ],
        prompt_results=[
            {"stopReason": "cancelled"},
            {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 5}},
        ],
    )
    events2 = [e async for e in TurnRunner(urgent_srv, EventMapper("s1"), spec(), "Go").run()]
    assert any(m == "session/cancel" for m, _ in urgent_srv.notifications)
    prompts2 = [p["prompt"][0]["text"] for m, p in urgent_srv.requests if m == "session/prompt"]
    assert len(prompts2) == 2 and "Stop now" in prompts2[1]
    assert events2[-1].type == "result" and not events2[-1].is_error and events2[-1].text == "Stopped cleanly."

    # 4. Rate-limit error emits LimitsEvent and error ResultEvent
    async def fake_usage(_key, **_kw):
        return "failed", [], False

    monkeypatch.setattr(opencode_go, "fetch_go_usage_report", fake_usage)
    quota_srv = FakeAcpServer(
        script=["finish_prompt"],
        prompt_results=[OpenCodeError("Go limit reached", rpc_code=-32603, rpc_data={"errorName": "provider.go-limit", "status": 429, "retryAfterMs": 300_000})],
    )
    events3 = [e async for e in TurnRunner(quota_srv, EventMapper("s1"), spec(), "Go").run()]
    assert any(e.type == "limits" and e.windows[0].name == "opencode_go_five_hour" and e.windows[0].status == "rejected" for e in events3)
    assert events3[-1].type == "result" and events3[-1].is_error and "Go limit" in (events3[-1].error or "")


async def test_review_edge_cases_permissions_race_interrupted_and_refusal(tmp_path, monkeypatch):
    notices.drain("oc1")
    monkeypatch.setattr(opencode_go, "NOTICE_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(opencode_go, "NOTICE_GRACE_SECONDS", 0)

    # 1. Read/none modes must NEVER select allow_always when allow_once is absent.
    srv_perm = FakeAcpServer([], [])
    always_only = [{"optionId": "always", "kind": "allow_always"}, {"optionId": "reject", "kind": "reject_once"}]
    await answer_server_request(srv_perm, {"id": 1, "method": "session/request_permission", "params": {"toolCall": {"name": "read", "kind": "read"}, "options": always_only}}, toolset="read")
    await answer_server_request(srv_perm, {"id": 2, "method": "session/request_permission", "params": {"toolCall": {"name": "plainboard_create_ticket", "kind": "other"}, "options": always_only}}, toolset="none")
    assert srv_perm.responses == [
        (1, {"outcome": {"outcome": "selected", "optionId": "reject"}}, None),
        (2, {"outcome": {"outcome": "selected", "optionId": "reject"}}, None),
    ]

    # 2. Message consumed by next_task while awaiting steering is not dropped when prompt completes.
    class SteeringRaceServer(FakeAcpServer):
        async def request(self, method: str, params=None, timeout: float = 30):
            self.requests.append((method, params or {}))
            if method == "_session/steering":
                await asyncio.sleep(0.03)  # let next_task consume the final chunk and finish prompt_fut
                self._finish_active()
                return {"outcome": "injected"}
            return {}

        async def next(self, timeout=None):
            if self.script:
                step = self.script.pop(0)
                if step == "delayed_chunk":
                    await asyncio.sleep(0.015)
                    return {"method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Final answer."}}}}
            await asyncio.sleep(10)
            return None

    notices.push("oc1", "Heads up")
    race_srv = SteeringRaceServer(script=["delayed_chunk"], prompt_results=[{"stopReason": "end_turn"}])
    race_events = [e async for e in TurnRunner(race_srv, EventMapper("s1"), spec(), "Start").run()]
    assert race_events[-1].type == "result" and race_events[-1].text == "Final answer."

    # 3. Urgent session/cancel racing with end_turn clears self.interrupted before the follow-up prompt.
    class RaceEndTurnServer(FakeAcpServer):
        async def notify(self, method: str, params=None):
            self.notifications.append((method, params or {}))
            if method == "session/cancel":
                # Simulate prompt finishing with end_turn before cancel took effect.
                self._finish_active()

    race_cancel_srv = RaceEndTurnServer(
        script=[
            {"method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": "tool_call", "toolCallId": "c1", "name": "shell", "kind": "execute", "status": "in_progress", "rawInput": {"command": "sleep 1"}}}},
            lambda: notices.push("oc1", "Urgent 1", urgent=True) or "wait",
            {"method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}}},
            lambda: notices.push("oc1", "Steer 2") or "wait",
            {"method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Done 2"}}}},
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "end_turn"}, {"stopReason": "end_turn"}],
        supports_steering=True,
    )
    runner_inst = TurnRunner(race_cancel_srv, EventMapper("s1"), spec(), "Go")
    ev_cancel = [e async for e in runner_inst.run()]
    assert runner_inst.interrupted is False
    assert any(m == "_session/steering" for m, _ in race_cancel_srv.requests)  # second prompt still steered!
    assert ev_cancel[-1].type == "result" and ev_cancel[-1].text == "Done 2"

    # 4. stopReason="refusal" fails TurnRunner cleanly.
    refuse_srv = FakeAcpServer(script=["finish_prompt"], prompt_results=[{"stopReason": "refusal"}])
    refuse_events = [e async for e in TurnRunner(refuse_srv, EventMapper("s1"), spec(), "Hi").run()]
    assert refuse_events[-1].type == "result" and refuse_events[-1].is_error and "refused" in (refuse_events[-1].error or "").lower()

    # 5. Legacy session/set_model: skipped when current_model matches; propagates OpenCodeError when rejected.
    provider = OpenCodeGoProvider()
    legacy_srv = FakeAcpServer([], [])
    await provider._apply_session_options(legacy_srv, "s1", [], "glm-5.3", None, "full", current_model="opencode-go/glm-5.3")
    assert legacy_srv.requests == []

    class RejectModelServer(FakeAcpServer):
        async def request(self, method: str, params=None, timeout: float = 30):
            self.requests.append((method, params or {}))
            if method == "session/set_model":
                raise OpenCodeError("model not found", rpc_code=-32602)
            return {}

    with pytest.raises(OpenCodeError, match="model not found"):
        await provider._apply_session_options(RejectModelServer([], []), "s1", [], "bad-model", None, "full")

    # 7. Bridge file is cleaned up even if prepare_config_dir raises before AcpServer starts.
    monkeypatch.setattr(opencode_go, "BRIDGE_DIR", tmp_path / "bridge_fail")
    monkeypatch.setattr(opencode_go.signins, "ROOT", tmp_path / "priv_fail")
    monkeypatch.setattr(opencode_go, "prepare_config_dir", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
    ws = tmp_path / "ws_fail"
    ws.mkdir()
    with pytest.raises(OSError, match="disk full"):
        _ = [e async for e in provider.run(spec(), ToolBridge(spec().bridge, ws))]
    assert list((tmp_path / "bridge_fail").glob("*.json")) == []


async def test_max_turns_stops_run_at_budget(monkeypatch):
    notices.drain("oc1")
    monkeypatch.setattr(opencode_go, "NOTICE_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(opencode_go, "NOTICE_GRACE_SECONDS", 0)

    def update(session_update: str, **fields) -> dict:
        return {"method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": session_update, **fields}}}

    def prompts(srv: FakeAcpServer) -> list[str]:
        return [p["prompt"][0]["text"] for m, p in srv.requests if m == "session/prompt"]

    # 1. A text-only turn uses one request and completes normally inside a one-turn budget.
    text_srv = FakeAcpServer(
        script=[
            update("agent_message_chunk", content={"type": "text", "text": "Only turn."}),
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "end_turn"}],
    )
    text_events = [e async for e in TurnRunner(text_srv, EventMapper("s1"), spec(max_turns=1), "Hi").run()]
    assert prompts(text_srv) == ["Hi"]
    assert text_events[-1].type == "result" and not text_events[-1].is_error
    assert text_events[-1].text == "Only turn." and text_events[-1].num_turns == 1

    # 2. The tool wave that exhausts the budget is cancelled instead of starting another request.
    tool_srv = FakeAcpServer(
        script=[
            update("tool_call", toolCallId="c1", name="shell", kind="execute", status="in_progress", rawInput={"command": "ls"}),
            update("tool_call_update", toolCallId="c1", status="completed"),
            update("agent_message_chunk", content={"type": "text", "text": "Not requested."}),
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "cancelled"}],
    )
    tool_events = [e async for e in TurnRunner(tool_srv, EventMapper("s1"), spec(max_turns=1), "Go").run()]
    assert prompts(tool_srv) == ["Go"]
    assert any(m == "session/cancel" for m, _ in tool_srv.notifications)
    assert tool_events[-1].type == "result" and tool_events[-1].is_error
    assert tool_events[-1].error == "Reached maximum turns (1)" and tool_events[-1].num_turns == 1

    # 3. A two-turn budget lets the request that follows a tool wave run to completion.
    two_turn_srv = FakeAcpServer(
        script=[
            update("tool_call", toolCallId="c1", name="shell", kind="execute", status="in_progress", rawInput={"command": "ls"}),
            update("tool_call_update", toolCallId="c1", status="completed"),
            update("agent_message_chunk", content={"type": "text", "text": "Answer."}),
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "end_turn"}],
    )
    two_turn_events = [e async for e in TurnRunner(two_turn_srv, EventMapper("s1"), spec(max_turns=2), "Go").run()]
    assert prompts(two_turn_srv) == ["Go"]
    assert not any(m == "session/cancel" for m, _ in two_turn_srv.notifications)
    assert two_turn_events[-1].type == "result" and not two_turn_events[-1].is_error
    assert two_turn_events[-1].text == "Answer." and two_turn_events[-1].num_turns == 2

    # 4. The drained tool update applies the same budget rule as the live loop, and a permission
    # request drained after the cancel is answered with the cancelled outcome.
    class DrainAtCapServer(FakeAcpServer):
        def drain_nowait(self) -> list:
            return [
                update("tool_call_update", toolCallId="c1", status="completed"),
                {"id": 7, "method": "session/request_permission", "params": {"toolCall": {"name": "shell", "kind": "execute", "rawInput": {"command": "ls"}}, "options": [{"optionId": "once", "kind": "allow_once"}]}},
            ]

    drain_srv = DrainAtCapServer(
        script=[update("tool_call", toolCallId="c1", name="shell", kind="execute", status="in_progress", rawInput={"command": "ls"}), "finish_prompt"],
        prompt_results=[{"stopReason": "end_turn"}],
    )
    drain_events = [e async for e in TurnRunner(drain_srv, EventMapper("s1"), spec(max_turns=1), "Go").run()]
    assert any(m == "session/cancel" for m, _ in drain_srv.notifications)
    assert drain_events[-1].type == "result" and drain_events[-1].is_error
    assert drain_events[-1].error == "Reached maximum turns (1)"
    assert drain_srv.responses == [(7, {"outcome": {"outcome": "cancelled"}}, None)]

    # 5. A pending notice cannot start a follow-up prompt once the budget is spent.
    notices.push("oc1", "One more thing")
    notice_srv = FakeAcpServer(
        script=[
            update("agent_message_chunk", content={"type": "text", "text": "Done."}),
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "end_turn"}],
    )
    notice_events = [e async for e in TurnRunner(notice_srv, EventMapper("s1"), spec(max_turns=1), "Hi").run()]
    assert prompts(notice_srv) == ["Hi"]
    assert notice_events[-1].type == "result" and not notice_events[-1].is_error and notice_events[-1].text == "Done."
    notices.drain("oc1")

    # 6. Another session's update neither clears the wave flag nor charges a turn.
    cross_srv = FakeAcpServer(
        script=[
            update("tool_call", toolCallId="c1", name="shell", kind="execute", status="in_progress", rawInput={"command": "ls"}),
            update("tool_call_update", toolCallId="c1", status="completed"),
            {"method": "session/update", "params": {"sessionId": "s2", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Other session."}}}},
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "end_turn"}],
    )
    cross_events = [e async for e in TurnRunner(cross_srv, EventMapper("s1"), spec(max_turns=2), "Go").run()]
    assert cross_events[-1].type == "result" and not cross_events[-1].is_error
    assert cross_events[-1].num_turns == 1  # the s2 chunk must not count as an s1 continuation

    # 7. When OpenCode ignores the budget cancel, the wait ends at the bound instead of hanging.
    class IgnoredCancelServer(FakeAcpServer):
        async def notify(self, method: str, params=None) -> None:
            self.notifications.append((method, params or {}))  # never finishes the active prompt

        async def next(self, timeout=None):
            if not self.script:
                await asyncio.sleep(10)
                return None
            return await super().next(timeout)

    monkeypatch.setattr(opencode_go, "MAX_TURNS_CANCEL_SECONDS", 0.05)
    hung_srv = IgnoredCancelServer(
        script=[
            update("tool_call", toolCallId="c1", name="shell", kind="execute", status="in_progress", rawInput={"command": "ls"}),
            update("tool_call_update", toolCallId="c1", status="completed"),
        ],
        prompt_results=[],
    )
    async with asyncio.timeout(1):
        hung_events = [e async for e in TurnRunner(hung_srv, EventMapper("s1"), spec(max_turns=1), "Go").run()]
    assert any(m == "session/cancel" for m, _ in hung_srv.notifications)
    assert hung_events[-1].type == "result" and hung_events[-1].is_error
    assert "did not stop" in (hung_events[-1].error or "") and hung_events[-1].num_turns == 1

    # 8. A failed follow-up prompt reports the same turn count as a successful one.
    notices.push("oc1", "Try again")
    fail_srv = FakeAcpServer(
        script=[
            update("agent_message_chunk", content={"type": "text", "text": "First."}),
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "end_turn", "usage": {"inputTokens": 5}}, OpenCodeError("provider exploded")],
    )
    fail_events = [e async for e in TurnRunner(fail_srv, EventMapper("s1"), spec(max_turns=2), "Hi").run()]
    assert prompts(fail_srv) == ["Hi", "Try again"]
    assert fail_events[-1].type == "result" and fail_events[-1].is_error
    assert "provider exploded" in (fail_events[-1].error or "") and fail_events[-1].num_turns == 2
    notices.drain("oc1")

    # 9. A stalled session/cancel write is bounded by the same deadline.
    class StalledCancelServer(IgnoredCancelServer):
        async def notify(self, method: str, params=None) -> None:
            self.notifications.append((method, params or {}))
            await asyncio.sleep(10)  # stdin.drain() never completes

    monkeypatch.setattr(opencode_go, "MAX_TURNS_CANCEL_SECONDS", 0.05)
    stalled_srv = StalledCancelServer(
        script=[
            update("tool_call", toolCallId="c1", name="shell", kind="execute", status="in_progress", rawInput={"command": "ls"}),
            update("tool_call_update", toolCallId="c1", status="completed"),
        ],
        prompt_results=[],
    )
    async with asyncio.timeout(1):
        stalled_events = [e async for e in TurnRunner(stalled_srv, EventMapper("s1"), spec(max_turns=1), "Go").run()]
    assert any(m == "session/cancel" for m, _ in stalled_srv.notifications)
    assert stalled_events[-1].type == "result" and stalled_events[-1].is_error
    assert "did not stop" in (stalled_events[-1].error or "")

    # 10. A permission request that arrives after the budget cancel is answered as cancelled.
    monkeypatch.setattr(opencode_go, "MAX_TURNS_CANCEL_SECONDS", 5)
    perm_srv = IgnoredCancelServer(
        script=[
            update("tool_call", toolCallId="c1", name="shell", kind="execute", status="in_progress", rawInput={"command": "ls"}),
            update("tool_call_update", toolCallId="c1", status="completed"),
            {"id": 42, "method": "session/request_permission", "params": {"toolCall": {"name": "shell", "kind": "execute", "rawInput": {"command": "rm -rf /tmp/x"}}, "options": [{"optionId": "once", "kind": "allow_once"}, {"optionId": "reject", "kind": "reject_once"}]}},
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "cancelled"}],
    )
    perm_events = [e async for e in TurnRunner(perm_srv, EventMapper("s1"), spec(max_turns=1), "Go").run()]
    assert perm_srv.responses == [(42, {"outcome": {"outcome": "cancelled"}}, None)]
    assert perm_events[-1].type == "result" and perm_events[-1].is_error
    assert perm_events[-1].error == "Reached maximum turns (1)"

    # 11. A permission response that stalls after the cancel ends at the bound instead of hanging.
    class StalledRespondServer(IgnoredCancelServer):
        async def respond(self, request_id, result=None, error=None, code=-32601) -> None:
            self.responses.append((request_id, result, error))
            await asyncio.sleep(10)  # stdin.drain() never completes

    monkeypatch.setattr(opencode_go, "MAX_TURNS_CANCEL_SECONDS", 0.05)
    stalled_respond_srv = StalledRespondServer(
        script=[
            update("tool_call", toolCallId="c1", name="shell", kind="execute", status="in_progress", rawInput={"command": "ls"}),
            update("tool_call_update", toolCallId="c1", status="completed"),
            {"id": 43, "method": "session/request_permission", "params": {"toolCall": {"name": "shell", "kind": "execute", "rawInput": {"command": "ls"}}, "options": [{"optionId": "once", "kind": "allow_once"}]}},
        ],
        prompt_results=[],
    )
    async with asyncio.timeout(1):
        stalled_respond_events = [e async for e in TurnRunner(stalled_respond_srv, EventMapper("s1"), spec(max_turns=1), "Go").run()]
    assert stalled_respond_srv.responses == [(43, {"outcome": {"outcome": "cancelled"}}, None)]
    assert stalled_respond_events[-1].type == "result" and stalled_respond_events[-1].is_error
    assert "did not stop" in (stalled_respond_events[-1].error or "") and stalled_respond_events[-1].num_turns == 1


async def test_end_to_end_fake_acp_subprocess_run_resume_complete_and_check(tmp_path, monkeypatch):
    """Spawn a real Python subprocess implementing OpenCode's ACP protocol over stdio to verify
    AcpServer framing, session/new, session/resume, session-not-found, complete(), and check()."""
    fake_script = tmp_path / "fake_opencode.py"
    fake_script.write_text(
        textwrap.dedent(
            """
            import json, os, sys
            from pathlib import Path

            log_path = Path(os.environ["FAKE_OC_LOG"])
            def record(entry):
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\\n")

            def send(obj):
                sys.stdout.write(json.dumps(obj) + "\\n")
                sys.stdout.flush()

            record({"env_api_key": os.environ.get("OPENCODE_API_KEY"), "agents_md": (Path(os.environ["OPENCODE_CONFIG_DIR"]) / "AGENTS.md").read_text(encoding="utf-8") if (Path(os.environ["OPENCODE_CONFIG_DIR"]) / "AGENTS.md").is_file() else ""})

            for line in sys.stdin:
                msg = json.loads(line)
                mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
                record({"method": method, "params": params})
                if method == "initialize":
                    send({
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "protocolVersion": 1,
                            "agentCapabilities": {
                                "loadSession": True,
                                "mcpCapabilities": {"http": True, "sse": False},
                                "sessionCapabilities": {"resume": {}, "delete": {}},
                            },
                            "_meta": {"steering": {"supported": True}},
                            "agentInfo": {"name": "OpenCode", "version": "2.4.2"},
                        },
                    })
                elif method == "session/new":
                    send({
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "sessionId": "ses_new_1",
                            "configOptions": [
                                {"id": "model", "category": "model", "type": "select", "currentValue": "opencode-go/glm-5.3", "options": [{"value": "opencode-go/glm-5.3", "name": "OpenCode Go / GLM-5.3"}, {"value": "opencode-go/deepseek-v4.1-flash", "name": "OpenCode Go / DeepSeek V4.1 Flash"}]},
                                {"id": "effort", "category": "thought_level", "type": "select", "currentValue": "default", "options": [{"value": "low"}, {"value": "high"}, {"value": "default"}]},
                                {"id": "mode", "category": "mode", "type": "select", "currentValue": "build", "options": [{"value": "build"}, {"value": "plan"}]},
                            ],
                        },
                    })
                elif method == "session/resume":
                    sid = params.get("sessionId")
                    if sid == "ses_missing":
                        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"session not found: {sid}", "data": {"sessionId": sid}}})
                    else:
                        send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": []}})
                elif method == "session/set_config_option":
                    send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": []}})
                elif method == "session/delete":
                    send({"jsonrpc": "2.0", "id": mid, "result": {}})
                elif method == "session/prompt":
                    sid = params["sessionId"]
                    prompt_txt = params["prompt"][0]["text"]
                    if "TRIGGER_REFUSAL" in prompt_txt:
                        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "refusal"}})
                    elif "TRIGGER_CANCEL" in prompt_txt:
                        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "cancelled"}})
                    else:
                        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OK"}}}})
                        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": 100, "size": 200000}}})
                        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 40, "outputTokens": 5, "thoughtTokens": 3, "cachedReadTokens": 10}}})
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )

    log_file = tmp_path / "acp.log"
    monkeypatch.setenv("FAKE_OC_LOG", str(log_file))
    monkeypatch.setattr(opencode_go, "SHARED_HOME", tmp_path / "shared")
    monkeypatch.setattr(opencode_go.signins, "ROOT", tmp_path / "private")
    monkeypatch.setattr(opencode_go, "BRIDGE_DIR", tmp_path / "bridge")

    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(program, *args, **kwargs):
        assert args == ("acp",)
        return await real_exec(sys.executable, str(fake_script), **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    usage_mode = {"complete": False}

    async def fake_usage_report(_key, **_kw):
        windows = [
            LimitWindow(name="opencode_go_five_hour", utilization=0.15, resets_at=1_900_000_000),
            LimitWindow(name="opencode_go_seven_day", utilization=0.25, resets_at=1_900_500_000),
        ]
        if usage_mode["complete"]:
            windows.append(LimitWindow(name="opencode_go_monthly", utilization=0.35, resets_at=1_902_000_000))
        return "ok", windows, usage_mode["complete"]

    monkeypatch.setattr(opencode_go, "fetch_go_usage_report", fake_usage_report)

    provider = OpenCodeGoProvider()
    ws = tmp_path / "ws"
    ws.mkdir()
    bridge = ToolBridge(spec().bridge, ws)

    # 1. Fresh run with partial 2-window report -> complete=False, covers=[]
    run_spec = spec(effort="high", max_turns=40)
    events = [e async for e in provider.run(run_spec, bridge)]
    assert events[0].type == "session" and events[0].session_id == "ses_new_1"
    assert any(e.type == "limits" and not e.complete and e.covers == [] and len(e.windows) == 2 for e in events)
    assert events[-1].type == "result" and not events[-1].is_error and events[-1].text == "OK" and events[-1].output_tokens == 8
    assert events[-1].num_turns == 1  # Well inside the 40-turn budget, so the run is not stopped.

    # Complete 3-window report -> complete=True and covers=ALL_USAGE_WINDOWS
    usage_mode["complete"] = True
    wins, covers = await provider.limits_report(Credentials(opencode_auth_mode="go_key", opencode_api_key="oc-test-key"))
    assert len(wins) == 3 and covers == list(ALL_USAGE_WINDOWS)
    events_full = [e async for e in provider.run(run_spec, bridge)]
    assert any(e.type == "limits" and e.complete and e.covers == list(ALL_USAGE_WINDOWS) and len(e.windows) == 3 for e in events_full)

    # Check logged RPC sequence: effort set to "high", AGENTS.md received system prompt
    entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert entries[0]["env_api_key"] == "oc-test-key" and entries[0]["agents_md"] == "You are a test agent."
    assert any(e.get("method") == "session/set_config_option" and e["params"]["configId"] == "effort" and e["params"]["value"] == "high" for e in entries)

    # 2. Resume missing session raises normalized "OpenCode session not found"
    with pytest.raises(RuntimeError, match="OpenCode session not found: ses_missing"):
        _ = [e async for e in provider.run(spec(resume_session_id="ses_missing"), bridge)]

    # 3. Complete + Check (with session/delete cleanup)
    comp = await provider.complete(
        CompletionSpec(
            provider="opencode_go",
            model="deepseek-v4.1-flash",
            system_prompt="Summarize.",
            prompt="Hi",
            credentials=Credentials(opencode_auth_mode="go_key", opencode_api_key="oc-test-key"),
        )
    )
    assert comp.text == "OK" and comp.input_tokens == 50 and comp.output_tokens == 8
    all_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert any(e.get("method") == "session/delete" and e["params"]["sessionId"] == "ses_new_1" for e in all_entries)

    # Refusal / cancellation in complete() must fail (never ok=True in check()).
    with pytest.raises(RuntimeError, match="refused"):
        await provider.complete(
            CompletionSpec(
                provider="opencode_go",
                model="deepseek-v4.1-flash",
                system_prompt="",
                prompt="TRIGGER_REFUSAL",
                credentials=Credentials(opencode_auth_mode="go_key", opencode_api_key="oc-test-key"),
            )
        )
    with pytest.raises(RuntimeError, match="cancelled"):
        await provider.complete(
            CompletionSpec(
                provider="opencode_go",
                model="deepseek-v4.1-flash",
                system_prompt="",
                prompt="TRIGGER_CANCEL",
                credentials=Credentials(opencode_auth_mode="go_key", opencode_api_key="oc-test-key"),
            )
        )

    check = await provider.check(
        CompletionSpec(
            provider="opencode_go",
            model="deepseek-v4.1-flash",
            system_prompt="Connectivity check",
            prompt="OK",
            credentials=Credentials(opencode_auth_mode="go_key", opencode_api_key="oc-test-key"),
        )
    )
    assert check.ok and check.detail == "deepseek-v4.1-flash: OK"
    assert await provider.plan(Credentials(opencode_auth_mode="go_key", opencode_api_key="oc-test-key")) == ("OpenCode Go", 1.0)


async def test_opencode_cli_updater(tmp_path, monkeypatch):
    installs: list[str] = []

    def setup_fake(newest: str, have: str = "2.4.2"):
        async def latest():
            return newest

        async def installed(_bin):
            return have

        async def install(version, root):
            installs.append(version)
            path = opencode_cli._bin(root, version)
            path.parent.mkdir(parents=True)
            path.write_text("#!/bin/sh\n")
            return path

        monkeypatch.setattr(opencode_cli, "latest", latest)
        monkeypatch.setattr(opencode_cli, "installed", installed)
        monkeypatch.setattr(opencode_cli, "install", install)
        monkeypatch.delenv("PLAINBOARD_OPENCODE_BIN", raising=False)
        monkeypatch.delenv("PLAINBOARD_OPENCODE_UPDATE", raising=False)

    async def passes(_bin):
        return None

    async def fails(_bin):
        raise RuntimeError("acp failed")

    setup_fake("2.5.0")
    assert opencode_cli.binary(tmp_path) == "opencode"
    assert await opencode_cli.update(tmp_path, check=passes) == "2.5.0"
    assert opencode_cli.binary(tmp_path) == str(tmp_path / "2.5.0" / "node_modules" / ".bin" / "opencode")

    # Transient --version failure when 2.5.0 is already current must preserve 2.5.0 (never delete it).
    async def broken_installed(_bin):
        raise RuntimeError("transient --version timeout")

    setup_fake("2.5.0")
    monkeypatch.setattr(opencode_cli, "installed", broken_installed)
    assert await opencode_cli.update(tmp_path, check=fails) is None
    assert (tmp_path / "2.5.0").is_dir() and opencode_cli.binary(tmp_path) == str(tmp_path / "2.5.0" / "node_modules" / ".bin" / "opencode")

    # A successful probe without a version uses the same marker fallback.
    setup_fake("2.5.0", have="unavailable")
    assert await opencode_cli.update(tmp_path, check=fails) is None
    assert installs == ["2.5.0"]

    # Recovery path: when no managed CLI exists and image CLI fails --version, newest is still installed.
    fresh_root = tmp_path / "fresh"
    setup_fake("2.5.1")
    monkeypatch.setattr(opencode_cli, "installed", broken_installed)
    assert await opencode_cli.update(fresh_root, check=passes) == "2.5.1"
    assert opencode_cli.binary(fresh_root) == str(fresh_root / "2.5.1" / "node_modules" / ".bin" / "opencode")

    # Failed version is recorded and not retried
    setup_fake("2.6.0", have="2.5.0")
    assert await opencode_cli.update(tmp_path, check=fails) is None
    assert not (tmp_path / "2.6.0").exists()
    assert await opencode_cli.update(tmp_path, check=passes) is None and installs == ["2.5.0", "2.5.1", "2.6.0"]

    # Prerelease ignored
    setup_fake("2.7.0-beta.1", have="2.5.0")
    assert await opencode_cli.update(tmp_path, check=passes) is None

    # Own binary disables update
    setup_fake("2.8.0", have="2.5.0")
    monkeypatch.setenv("PLAINBOARD_OPENCODE_BIN", "/opt/my-opencode")
    assert await opencode_cli.update(tmp_path, check=passes) is None and opencode_cli.binary(tmp_path) == "/opt/my-opencode"


async def test_steered_notices_keep_their_keys_and_count_as_read_once_delivered(monkeypatch):
    """PlainBoard's notice keys (#204): a steered notice is reported read; one the steering refused keeps its key
    and is reported read only when the follow-up prompt hands it over."""
    notices.discard("oc1")
    monkeypatch.setattr(opencode_go, "NOTICE_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(opencode_go, "NOTICE_GRACE_SECONDS", 0)
    steered = FakeAcpServer(
        script=[lambda: notices.push("oc1", "Also check lint", key="k1") or "wait", "finish_prompt"],
        prompt_results=[{"stopReason": "end_turn"}],
        steering_outcomes=[{"outcome": "steered"}],
    )
    [e async for e in TurnRunner(steered, EventMapper("s1"), spec(), "Start").run()]
    assert notices.read("oc1") == ["k1"]

    before_delivery: list[list[str]] = []
    refused = FakeAcpServer(
        script=[
            lambda: notices.push("oc1", "Also check docs", key="k2") or "wait",
            "wait",
            lambda: before_delivery.append(notices.read("oc1")) or "finish_prompt",  # refused, not yet handed over
            "finish_prompt",
        ],
        prompt_results=[{"stopReason": "end_turn"}, {"stopReason": "end_turn"}],
        steering_outcomes=[{"outcome": "promptRequired"}],
    )
    [e async for e in TurnRunner(refused, EventMapper("s1"), spec(), "Start").run()]
    assert [p["prompt"][0]["text"] for m, p in refused.requests if m == "session/prompt"] == ["Start", "Also check docs"]
    assert any(m == "_session/steering" for m, _ in refused.requests)
    assert before_delivery == [[]]
    assert notices.read("oc1") == ["k2"]
