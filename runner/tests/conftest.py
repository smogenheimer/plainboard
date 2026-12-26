from pathlib import Path

import pytest

from plainboard_runner import errors, signins


@pytest.fixture(autouse=True)
def _error_log(tmp_path_factory, monkeypatch):
    """The tests' errors never go into the real ~/.plainboard/runner-errors.log (PLAINBOARD_RUNNER_ERRORS)."""
    monkeypatch.setattr(errors, "ERROR_LOG", tmp_path_factory.getbasetemp() / "runner-errors.log")


@pytest.fixture(autouse=True)
def _own_signins(tmp_path_factory, monkeypatch):
    """The tests never touch the real sign-in folder under the temp folder (signins.ROOT): the runner's start
    removes it, and on a machine where a runner is working that signs every running agent out
    ("Not logged in · Please run /login")."""
    monkeypatch.setattr(signins, "ROOT", tmp_path_factory.getbasetemp() / "plainboard-signins")


@pytest.fixture(autouse=True)
def _no_cli_lookups(monkeypatch):
    """No test starts Claude Code for its list of models or installs a Codex CLI (codex_cli) by itself."""
    from plainboard_runner import claude_cli, codex_cli, gemini_cli
    from plainboard_runner.providers.claude_code import ClaudeCodeProvider

    async def nothing(*_args):
        return None

    async def no_models(_self):
        return [], []

    monkeypatch.setattr(codex_cli, "keep_current", nothing)
    monkeypatch.setattr(gemini_cli, "keep_current", nothing)
    monkeypatch.setattr(claude_cli, "keep_current", nothing)
    monkeypatch.setattr(claude_cli, "ROOT", Path("/nonexistent/claude-cli"))
    monkeypatch.setattr(ClaudeCodeProvider, "_cli_models", no_models)
