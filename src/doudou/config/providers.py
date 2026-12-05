"""模型 provider 名称与凭据要求。"""

from __future__ import annotations

API_KEY_PROVIDERS = frozenset(
    {
        "openai",
        "azure_openai",
        "anthropic",
        "deepseek",
        "google_genai",
        "google_vertexai",
        "groq",
        "mistralai",
        "openrouter",
    }
)


def provider_of(spec: str) -> str | None:
    """从 ``provider:model`` 里取出 provider；没有冒号时返回 ``None``。"""
    provider, sep, _ = spec.strip().partition(":")
    return provider.strip().lower() if sep else None


__all__ = ["API_KEY_PROVIDERS", "provider_of"]
