"""从模型配置查询 provider 的凭据与地址。"""

from __future__ import annotations

from doudou.config.providers import provider_of
from doudou.config.schema import ModelConfig


def model_api_key(config: ModelConfig, provider: str | None) -> str | None:
    """优先使用 provider 专属密钥，主 provider 可使用通用密钥。"""
    if provider is None:
        return None
    return config.api_keys.get(provider) or (
        config.api_key if provider == provider_of(config.primary) else None
    )


def model_base_url(config: ModelConfig, provider: str | None) -> str | None:
    """优先使用 provider 专属地址，主 provider 可使用通用地址。"""
    if provider is None:
        return None
    return config.base_urls.get(provider) or (
        config.base_url if provider == provider_of(config.primary) else None
    )
