"""Provider registry. To add a provider: implement ``Provider`` and register it here."""

from __future__ import annotations

from .base import Provider

_PROVIDERS: dict[str, Provider] = {}


def register_provider(provider: Provider) -> None:
    _PROVIDERS[provider.name] = provider


def get_provider(name: str) -> Provider:
    try:
        return _PROVIDERS[name]
    except KeyError:
        raise KeyError(f"Unknown provider '{name}'. Available: {', '.join(_PROVIDERS)}") from None


def list_providers() -> list[Provider]:
    return list(_PROVIDERS.values())


def _register_builtin() -> None:
    from .antigravity import AntigravityProvider
    from .claude_code import ClaudeCodeProvider
    from .codex import CodexProvider
    from .endpoints import providers as endpoint_providers
    from .gemini_cli import GeminiCliProvider
    from .mock import MockProvider
    from .opencode_go import OpenCodeGoProvider

    register_provider(ClaudeCodeProvider())
    register_provider(CodexProvider())
    register_provider(AntigravityProvider())
    register_provider(GeminiCliProvider())
    register_provider(OpenCodeGoProvider())
    for provider in endpoint_providers():
        register_provider(provider)
    register_provider(MockProvider())


_register_builtin()
