"""Chat model factory: provider, base_url, fallbacks, retries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk, ChatResult

from doudou.agent.testing import demo_model
from doudou.config.loader import Settings
from doudou.config.providers import API_KEY_PROVIDERS, provider_of
from doudou.config.schema import ModelConfig
from doudou.config.settings import model_api_key, model_base_url
from doudou.observability.logging import get_logger

logger = get_logger(__name__)


class ModelBuildError(RuntimeError):
    """无法构造模型时抛出，消息里会带上可操作的修复建议。"""


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """解析后的 ``provider:model`` 描述。"""

    raw: str
    provider: str | None
    model: str

    @property
    def is_scripted(self) -> bool:
        return self.provider == "scripted"


def parse_spec(spec: str) -> ModelSpec:
    """拆分 ``provider:model``。

    - ``openai:gpt-5.5``   → provider=openai, model=gpt-5.5
    - ``gpt-5.5``          → provider=None（由 langchain 自行推断）
    - ``scripted:demo``    → 内置离线模型
    """
    raw = spec.strip()
    if not raw:
        raise ModelBuildError("模型标识为空，请在 config 的 model.primary 或 --model 中指定")
    _, sep, model = raw.partition(":")
    if not sep:
        return ModelSpec(raw=raw, provider=None, model=raw)
    # ollama:llama3 这类没有冒号的 provider 前缀也要能识别
    return ModelSpec(raw=raw, provider=provider_of(raw), model=model.strip())


def credential_hint(spec: ModelSpec) -> tuple[str, str] | None:
    """返回 ``(变量名, 提示语)``；该 provider 不需要凭据时返回 ``None``。"""
    if spec.provider is None or spec.is_scripted:
        return None
    if spec.provider not in API_KEY_PROVIDERS:
        return None
    return (
        "DOUDOU_MODEL_API_KEY",
        f"模型 {spec.raw} 需要 API Key，请在 .env 设置 DOUDOU_MODEL_API_KEY"
        "（多 provider 用 DOUDOU_MODEL_API_KEYS）",
    )


def build_model(
    config: ModelConfig,
    *,
    settings: Settings | None = None,
    spec: str | None = None,
    extra: dict[str, Any] | None = None,
) -> BaseChatModel:
    """按配置构造聊天模型。

    Args:
        config: ``config.model`` 段。
        settings: 完整配置，用于复用 DeepSeek 搜索密钥。
        spec: 覆盖 ``config.primary``（CLI 的 ``--model``）。
        extra: 追加给 ``init_chat_model`` 的参数。

    Raises:
        ModelBuildError: 标识非法、缺少 provider 包或缺少凭据。
    """
    resolved = parse_spec(spec or config.primary)

    if resolved.is_scripted:
        return _build_scripted(resolved)

    kwargs: dict[str, Any] = {
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
        "timeout": config.timeout,
        "max_retries": config.max_retries,
    }
    base_url = model_base_url(config, resolved.provider)
    if base_url:
        kwargs["base_url"] = base_url
    api_key = (
        settings.model_api_key(resolved.provider)
        if settings is not None
        else model_api_key(config, resolved.provider)
    )
    if api_key:
        kwargs["api_key"] = api_key
    kwargs.update(extra or {})
    kwargs = {key: value for key, value in kwargs.items() if value is not None}

    from langchain.chat_models import init_chat_model

    try:
        if resolved.provider == "openai":
            return _build_openai_model(resolved.model, **kwargs)
        return cast("BaseChatModel", init_chat_model(resolved.raw, **kwargs))
    except ImportError as exc:
        provider = resolved.provider or "<无法推断>"
        raise ModelBuildError(
            f"缺少 provider {provider!r} 的依赖包。安装对应的 langchain 集成包后重试，"
            f"例如 `uv sync --extra anthropic`。原始错误：{exc}"
        ) from exc
    except Exception as exc:
        hint = credential_hint(resolved)
        suffix = f"\n提示：{hint[1]}" if hint else ""
        raise ModelBuildError(f"构造模型 {resolved.raw!r} 失败：{exc}{suffix}") from exc


def _build_openai_model(model_name: str, **kwargs: Any) -> BaseChatModel:
    """构造支持保留 ``reasoning_content`` 的 OpenAI 兼容模型客户端。

    标准 ``ChatOpenAI`` 会丢弃 DeepSeek/兼容网关在思考模式下返回的 ``reasoning_content``，
    导致多步工具调用在第 2 步回传历史时被上游以 400 拒绝。这里在最小子类里补齐提取与回传。
    """
    from langchain_openai import ChatOpenAI

    class _CompatibleChatOpenAI(ChatOpenAI):
        """在 OpenAI Chat Completions 流式/非流式与请求序列化中透传 ``reasoning_content``。"""

        def _convert_chunk_to_generation_chunk(
            self,
            chunk: dict[Any, Any],
            default_chunk_class: type[Any],
            base_generation_info: dict[str, Any] | None,
        ) -> ChatGenerationChunk | None:
            generation_chunk = super()._convert_chunk_to_generation_chunk(
                chunk, default_chunk_class, base_generation_info
            )
            if generation_chunk is None or not isinstance(generation_chunk.message, AIMessageChunk):
                return generation_chunk
            choices = chunk.get("choices") or (chunk.get("chunk") or {}).get("choices") or []
            if choices and isinstance(choices[0], dict):
                delta = choices[0].get("delta") or {}
                reasoning = delta.get("reasoning_content") if isinstance(delta, dict) else None
                if isinstance(reasoning, str) and reasoning:
                    generation_chunk.message.additional_kwargs["reasoning_content"] = reasoning
            return generation_chunk

        def _create_chat_result(
            self,
            response: Any,
            generation_info: dict[str, Any] | None = None,
        ) -> ChatResult:
            result = super()._create_chat_result(response, generation_info)
            response_dict = (
                response if isinstance(response, dict) else response.model_dump(warnings=False)
            )
            choices = response_dict.get("choices") or []
            for gen, choice in zip(result.generations, choices, strict=False):
                if not isinstance(gen.message, AIMessage) or not isinstance(choice, dict):
                    continue
                raw_msg = choice.get("message") or {}
                reasoning = raw_msg.get("reasoning_content") if isinstance(raw_msg, dict) else None
                if isinstance(reasoning, str) and reasoning:
                    gen.message.additional_kwargs["reasoning_content"] = reasoning
            return result

        def _get_request_payload(
            self,
            input_: Any,
            *,
            stop: list[str] | None = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            messages = self._convert_input(input_).to_messages()
            payload = super()._get_request_payload(input_, stop=stop, **kwargs)
            if self._use_responses_api(payload):
                return payload
            raw_messages = payload.get("messages")
            if not isinstance(raw_messages, list):
                return payload
            for msg, out_dict in zip(messages, raw_messages, strict=False):
                if (
                    isinstance(msg, AIMessage)
                    and isinstance(out_dict, dict)
                    and out_dict.get("role") == "assistant"
                ):
                    reasoning = msg.additional_kwargs.get("reasoning_content")
                    if isinstance(reasoning, str) and reasoning:
                        out_dict["reasoning_content"] = reasoning
            return payload

    return cast("BaseChatModel", _CompatibleChatOpenAI(model=model_name, **kwargs))


def _build_scripted(resolved: ModelSpec) -> BaseChatModel:
    """内置离线模型：不访问网络，用于 CI 与本地自检。"""
    name = resolved.model or "demo"
    if name in {"demo", "offline"}:
        logger.info("model.scripted", name=name)
        return demo_model()
    if name.startswith("echo:"):
        return GenericFakeChatModel(messages=iter([name.removeprefix("echo:")]))
    raise ModelBuildError(f"未知的离线模型 {name!r}，可用值：scripted:demo、scripted:echo:<文本>")


def build_fallback_models(
    config: ModelConfig, *, settings: Settings | None = None
) -> list[BaseChatModel]:
    """构造 fallback 模型列表；单个失败只告警，不影响主链路。"""
    models: list[BaseChatModel] = []
    for spec in config.fallbacks:
        try:
            models.append(build_model(config, settings=settings, spec=spec))
        except ModelBuildError as exc:
            logger.warning("model.fallback_build_failed", spec=spec, error=str(exc))
    return models


__all__ = [
    "ModelBuildError",
    "ModelSpec",
    "build_fallback_models",
    "build_model",
    "credential_hint",
    "parse_spec",
]
