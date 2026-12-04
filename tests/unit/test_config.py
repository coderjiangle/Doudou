"""配置加载：默认值、YAML、环境变量优先级与脱敏。"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from doudou.config.loader import (
    Settings,
    deep_merge,
    get_settings,
    load_settings,
    load_yaml,
    reset_settings_cache,
)
from doudou.config.paths import default_database_url, home_path
from doudou.config.schema import AppConfig
from doudou.security.secrets import mask, redact
from tests.conftest import MINIMAL_CONFIG


def test_defaults_are_usable_without_any_file(tmp_path: Path) -> None:
    """没有 config.yaml 时也能启动：全部走默认值。"""
    settings = load_settings(
        config_dir=tmp_path / "nope", env_file=tmp_path / "no.env", use_env=False
    )

    assert settings.app.agent.name == "Doudou"
    assert settings.app.model.primary == "openai:gpt-5.5"
    assert settings.app.server.port == 8000
    assert settings.config_file is None
    assert settings.loaded_files == ()


def test_default_layout_is_under_doudou_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认配置/数据/工作区/Skill 都落在 ``~/.doudou``（可被 DOUDOU_HOME 覆盖）。"""
    monkeypatch.setenv("DOUDOU_HOME", str(tmp_path))

    settings = load_settings(env_file=tmp_path / "no.env", use_env=False)

    assert settings.home_dir == tmp_path
    assert settings.config_dir == tmp_path / "config"
    assert settings.root_dir == tmp_path / "workspace"
    assert settings.app.storage.database_url == (
        f"sqlite+aiosqlite:///{(tmp_path / 'data' / 'doudou.db').as_posix()}"
    )
    assert settings.skills_dirs == (tmp_path / "skills",)


def test_home_can_come_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``DOUDOU_HOME`` 写在 .env 里也应影响默认路径。"""
    monkeypatch.delenv("DOUDOU_HOME", raising=False)
    home = tmp_path / "custom-doudou"
    env_file = tmp_path / "doudou.env"
    env_file.write_text(f"DOUDOU_HOME={home}\n", encoding="utf-8")

    settings = load_settings(env_file=env_file)

    assert settings.home_dir == home
    assert settings.config_dir == home / "config"
    assert settings.root_dir == home / "workspace"
    assert settings.skills_dirs == (home / "skills",)


def test_yaml_overrides_defaults(settings: Settings) -> None:
    assert settings.app.agent.name == "TestDoudou"
    assert settings.app.agent.max_steps == 4
    assert settings.app.agent.interrupt_on == {"add": True}
    assert settings.config_file is not None
    assert settings.config_file.name == "config.yaml"
    assert settings.loaded_files == (settings.config_file,)


def test_env_overrides_yaml(settings_factory) -> None:  # type: ignore[no-untyped-def]
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG,
        env={
            "DOUDOU_AGENT_NAME": "EnvName",
            "DOUDOU_SERVER_PORT": "9123",
            "DOUDOU_MODEL_PRIMARY": "scripted:demo",
        },
    )

    assert settings.app.agent.name == "EnvName"
    assert settings.app.server.port == 9123
    assert settings.app.model.primary == "scripted:demo"


def test_api_token_is_meta_config(settings_factory) -> None:  # type: ignore[no-untyped-def]
    """DOUDOU_API_TOKEN 属于元配置，不应污染 AppConfig（extra=forbid 会报错）。"""
    settings = settings_factory(config_yaml=MINIMAL_CONFIG, env={"DOUDOU_API_TOKEN": "s3cret"})

    assert settings.api_token == "s3cret"


def test_use_env_false_ignores_process_env(settings_factory, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("DOUDOU_AGENT_NAME", "ShouldBeIgnored")

    settings = settings_factory(config_yaml=MINIMAL_CONFIG, use_env=False)

    assert settings.app.agent.name == "TestDoudou"


def test_unknown_yaml_key_is_rejected(settings_factory) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValidationError):
        settings_factory(config_yaml="agent:\n  max_stpes: 3\n")


@pytest.mark.parametrize(
    "payload",
    [
        {"version": 1},
        {"runtime": {"debug": True}},
        {"server": {"workers": 1}},
        {"channels": {"cli": {"enabled": False}}},
        {"observability": {"metrics": {"enabled": False}}},
        {"observability": {"cost": {"currency": "USD"}}},
        {"mcp": {"call_timeout": 60}},
        {"mcp": {"defaults": {"retries": 1}}},
        {"mcp": {"servers": [{"name": "s", "command": "python", "retries": 1}]}},
    ],
)
def test_removed_config_fields_are_rejected(payload: dict[str, object]) -> None:
    """删除的配置不留兼容入口，避免继续接受没有实际作用的设置。"""
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AppConfig.model_validate(payload)


@pytest.mark.parametrize(
    "config_yaml",
    [
        "channels:\n  webhook:\n    enabled: false\n",
        "channels:\n  feishu:\n    mode: websocket\n",
        "channels:\n  feishu:\n    encrypt_key: x\n",
        "channels:\n  feishu:\n    verification_token: x\n",
    ],
)
def test_unimplemented_channel_fields_are_rejected(
    settings_factory,  # type: ignore[no-untyped-def]
    config_yaml: str,
) -> None:
    """未实现的 webhook / 飞书 callback 字段不再保留空壳，配置出现时应直接拒绝。"""
    with pytest.raises(ValidationError):
        settings_factory(config_yaml=config_yaml)


def test_secrets_read_from_env(settings_factory) -> None:  # type: ignore[no-untyped-def]
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG,
        env={
            "DOUDOU_MODEL_API_KEY": "sk-test",
            "DOUDOU_CHANNELS_FEISHU_APP_SECRET": "shh",
        },
    )

    assert settings.app.model.api_key == "sk-test"
    assert settings.app.channels.feishu.app_secret == "shh"
    # Secrets 只是派生视图：主 provider 是 openai，所以能按 provider 取到。
    assert settings.secrets.openai_api_key == "sk-test"
    assert settings.secrets.feishu_app_secret == "shh"


def test_feishu_base_url_secret_is_applied_to_channel(settings_factory) -> None:  # type: ignore[no-untyped-def]
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG,
        env={"DOUDOU_CHANNELS_FEISHU_BASE_URL": "https://open.larksuite.com"},
    )

    assert settings.app.channels.feishu.base_url == "https://open.larksuite.com"


def test_feishu_env_overrides_yaml(settings_factory) -> None:  # type: ignore[no-untyped-def]
    """环境变量必须覆盖 config.yaml。"""
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG
        + (
            "channels:\n"
            "  feishu:\n"
            "    app_id: yaml-app\n"
            "    app_secret: yaml-secret\n"
            "    base_url: https://open.feishu.cn\n"
        ),
        env={
            "DOUDOU_CHANNELS_FEISHU_APP_ID": "env-app",
            "DOUDOU_CHANNELS_FEISHU_APP_SECRET": "env-secret",
            "DOUDOU_CHANNELS_FEISHU_BASE_URL": "https://open.larksuite.com",
        },
    )

    feishu = settings.app.channels.feishu
    assert feishu.app_id == "env-app"
    assert feishu.app_secret == "env-secret"
    assert feishu.base_url == "https://open.larksuite.com"


def test_openai_base_url_env_overrides_yaml(settings_factory) -> None:  # type: ignore[no-untyped-def]
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG
        + "model:\n  primary: openai:gpt-5.5\n  base_url: https://yaml.example/v1\n",
        env={"DOUDOU_MODEL_BASE_URL": "https://env.example/v1"},
    )

    assert settings.app.model.base_url == "https://env.example/v1"


def test_structured_values_are_json(settings_factory) -> None:  # type: ignore[no-untyped-def]
    """列表/字典字段用 JSON，单下划线不会破坏字段名里的下划线。"""
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG,
        env={
            "DOUDOU_MODEL_API_KEYS": '{"openai": "sk-a", "anthropic": "sk-b"}',
            "DOUDOU_AGENT_INTERRUPT_ON": '{"workspace_write": false}',
        },
    )

    assert settings.app.model.api_keys["anthropic"] == "sk-b"
    assert settings.app.agent.interrupt_on["workspace_write"] is False


def test_base_urls_are_provider_scoped(settings_factory) -> None:  # type: ignore[no-untyped-def]
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG,
        env={"DOUDOU_MODEL_BASE_URLS": '{"openai": "https://env.example"}'},
    )

    assert settings.app.model.base_urls == {"openai": "https://env.example"}
    assert settings.secrets.openai_base_url == "https://env.example"
    assert settings.secrets.anthropic_base_url is None


def test_env_path_uses_single_underscore(settings_factory) -> None:  # type: ignore[no-untyped-def]
    """``DOUDOU_MODEL_MAX_TOKENS`` 必须落到 ``model.max_tokens``。"""
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG,
        env={
            "DOUDOU_SERVER_PORT": "8080",
            "DOUDOU_MODEL_MAX_TOKENS": "1234",
        },
    )

    assert settings.app.server.port == 8080
    assert settings.app.model.max_tokens == 1234


# --------------------------------------------------------------------------- 路径解析


def test_paths_are_resolved_and_normalised(settings: Settings) -> None:
    assert len(settings.skills_dirs) == 1
    # 相对 config_dir 解析，且「..」已被规范化掉
    assert settings.skills_dirs[0] == settings.config_dir.parent / "skills"
    assert all(".." not in str(item) for item in settings.skills_dirs)


def test_system_prompt_and_related_paths(settings: Settings) -> None:
    assert settings.system_prompt_path == settings.config_dir / "prompts" / "system.md"
    assert settings.system_prompt_path is not None
    assert settings.system_prompt_path.is_file()
    assert settings.root_dir.is_absolute()
    assert ".." not in str(settings.root_dir)


# --------------------------------------------------------------------------- 脱敏


def test_describe_redacts_sensitive_values(settings_factory) -> None:  # type: ignore[no-untyped-def]
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG, env={"DOUDOU_API_TOKEN": "topsecret123"}
    )

    described = settings.describe()

    assert described["api_token"] != "topsecret123"
    assert "topsecret123" not in str(described)


def test_redact_only_touches_sensitive_keys() -> None:
    payload = {"api_key": "abcdef123456", "port": 8000, "nested": {"token": "xyzxyzxyz"}}

    redacted = redact(payload)

    assert redacted["port"] == 8000
    assert redacted["api_key"].startswith("abcd")
    assert redacted["api_key"].endswith("********")
    assert redacted["nested"]["token"] != "xyzxyzxyz"


def test_redact_masks_nested_values_under_sensitive_key() -> None:
    payload = {"api_keys": {"openai": "sk-abcdef123456", "anthropic": "sk-ant-987"}}

    redacted = redact(payload)

    assert redacted["api_keys"]["openai"] != "sk-abcdef123456"
    assert "sk-abcdef123456" not in str(redacted)
    assert "sk-ant-987" not in str(redacted)


def test_describe_redacts_api_keys_and_channel_secrets(settings_factory) -> None:  # type: ignore[no-untyped-def]
    settings = settings_factory(
        config_yaml=MINIMAL_CONFIG,
        env={
            "DOUDOU_MODEL_API_KEYS": '{"openai": "sk-nested-secret"}',
            "DOUDOU_CHANNELS_FEISHU_APP_SECRET": "feishu-app-secret",
        },
    )

    shown = str(settings.describe())

    assert "sk-nested-secret" not in shown
    assert "feishu-app-secret" not in shown


def test_mask_edge_cases() -> None:
    assert mask("") == ""
    assert mask("abc") == "********"


# --------------------------------------------------------------------------- 工具函数


def test_deep_merge() -> None:
    base = {"a": {"b": 1, "c": 2}, "list": [1, 2], "scalar": "x"}
    override = {"a": {"c": 3, "d": 4}, "list": [9], "scalar": "y"}

    merged = deep_merge(base, override)

    assert merged == {"a": {"b": 1, "c": 3, "d": 4}, "list": [9], "scalar": "y"}
    # 不修改入参
    assert base["a"] == {"b": 1, "c": 2}


def test_settings_cache_can_be_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOUDOU_HOME", str(tmp_path))
    monkeypatch.setenv("DOUDOU_ENV_FILE", str(tmp_path / "no.env"))
    reset_settings_cache()
    try:
        first = get_settings()
        assert get_settings() is first

        reset_settings_cache()
        assert get_settings() is not first
    finally:
        reset_settings_cache()


def test_env_names_follow_config_paths() -> None:
    """所有环境变量都以 DOUDOU_ 开头，后缀就是 config.yaml 的路径。"""
    from doudou.config.env import CONFIG_ENV_PATHS

    assert CONFIG_ENV_PATHS["DOUDOU_MODEL_PRIMARY"] == "model.primary"
    assert CONFIG_ENV_PATHS["DOUDOU_MODEL_MAX_TOKENS"] == "model.max_tokens"
    assert CONFIG_ENV_PATHS["DOUDOU_MODEL_API_KEY"] == "model.api_key"
    assert CONFIG_ENV_PATHS["DOUDOU_CHANNELS_FEISHU_APP_SECRET"] == "channels.feishu.app_secret"
    assert all(name.startswith("DOUDOU_") for name in CONFIG_ENV_PATHS)


def test_app_config_defaults_are_complete() -> None:
    """AppConfig 的所有段落都有默认值，保证无配置文件也能构建。"""
    config = AppConfig()
    assert config.channels.cli.show_reasoning is True
    assert config.mcp.enabled is True
    assert config.storage.history == "database"
    assert config.filesystem.root_dir == home_path("workspace")
    assert config.storage.database_url == default_database_url()
    assert config.agent.memory_files == []
    assert config.agent.skills == ["../skills/"]
    assert config.tools.browser.user_data_dir == home_path("data", "browser-profile")
    assert config.channels.voice.models_dir == home_path("data", "models", "voice")


def test_repo_config_keeps_assistant_memory_separate() -> None:
    """仓库配置里，助手记忆只有 ``config/AGENTS.md``。

    仓库根的 ``AGENTS.md`` 是给编码工具的项目约定：它每轮都会占提示词预算，而且会被
    ``remember`` 攒出来的个人偏好污染。这条断言把「不进助手提示词」钉住。
    """
    repo = Path(__file__).resolve().parents[2]
    raw = load_yaml(repo / "config" / "config.yaml")

    memory_files = raw["agent"]["memory_files"]

    assert memory_files == ["config/AGENTS.md"]  # 也是 remember 的回写目标
    assert (repo / "config" / "AGENTS.md").is_file()
