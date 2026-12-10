"""CLI 端到端：通过 typer 命令行入口跑完整链路（离线）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, BaseMessage
from typer.testing import CliRunner

from doudou.agent.testing import ScriptedChatModel
from doudou.channels.cli_channel import CliChannel
from doudou.cli.main import app
from doudou.tools.builtin import browser
from tests.unit.test_image_input import PNG_BYTES, PNG_URL

runner = CliRunner()

CONFIG = """\
runtime:
  log_level: ERROR
  timezone: Asia/Shanghai
agent:
  name: CliTest
  system_prompt_file: null
  skills: []
"""


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    root = tmp_path / "config"
    root.mkdir()
    (root / "config.yaml").write_text(CONFIG, encoding="utf-8")
    return root


def invoke(*args: str) -> object:
    return runner.invoke(app, list(args), catch_exceptions=False)


# --------------------------------------------------------------------------- 基础


def test_version() -> None:
    from doudou.version import __version__

    result = invoke("version")

    assert result.exit_code == 0  # type: ignore[attr-defined]
    assert __version__ in result.stdout  # type: ignore[attr-defined]


def test_help_lists_commands() -> None:
    output = invoke("--help").stdout  # type: ignore[attr-defined]

    for command in ("chat", "ask", "tools", "skills", "config", "init"):
        assert command in output


def test_ask_exit_stops_browser_driver(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """实际走单进程 ask 退出，验证在创建驱动的事件循环中等待 stop() 完成。"""
    monkeypatch.chdir(config_dir.parent)
    monkeypatch.setenv("DOUDOU_HOME", str(config_dir.parent))
    monkeypatch.setenv("DOUDOU_TOOLS_BROWSER_ENABLED", "true")
    monkeypatch.setenv("DOUDOU_MCP_ENABLED", "false")
    monkeypatch.setenv("DOUDOU_SCHEDULER_ENABLED", "false")
    monkeypatch.setattr(browser, "playwright_available", lambda: True)
    started: list[asyncio.AbstractEventLoop] = []
    stopped: list[asyncio.AbstractEventLoop] = []

    async def stop() -> None:
        await asyncio.sleep(0)
        stopped.append(asyncio.get_running_loop())

    async def list_tabs(backend: browser.PlaywrightBrowserBackend) -> str:
        started.append(asyncio.get_running_loop())
        monkeypatch.setattr(backend, "_playwright", SimpleNamespace(stop=stop))
        return "test tab"

    original_ask = CliChannel.ask

    async def ask_with_browser(
        channel: CliChannel,
        text: str,
        *,
        conversation_id: str = "local",
        images: object = (),
    ) -> object:
        tool = next(tool for tool in channel.runner.bundle.tools if tool.name == "browser_tabs")
        assert await tool.ainvoke({}) == "test tab"
        return await original_ask(
            channel,
            text,
            conversation_id=conversation_id,
            images=images,  # type: ignore[arg-type]
        )

    monkeypatch.setattr(browser.PlaywrightBrowserBackend, "list_tabs", list_tabs)
    monkeypatch.setattr(CliChannel, "ask", ask_with_browser)
    result = runner.invoke(
        app,
        ["ask", "你好", "--model", "scripted:demo", "--config-dir", str(config_dir)],
    )

    assert result.exit_code == 0, result.output
    assert len(started) == 1
    assert stopped == started


@pytest.mark.parametrize("subcommand", ["chat", "voice"])
def test_chat_and_voice_no_longer_accept_local_flag(subcommand: str) -> None:
    result = runner.invoke(app, [subcommand, "--local"])
    assert result.exit_code != 0


def test_chat_ephemeral_serve_starts_replies_and_stops_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认 doudou chat 会拉起临时 serve 并在 /exit 时关闭，不留常驻进程。"""
    home = tmp_path / "home"
    cfg = home / "config"
    cfg.mkdir(parents=True)
    db_path = (home / "data" / "doudou.db").as_posix()
    (cfg / "config.yaml").write_text(
        f"""\
runtime:
  log_level: ERROR
  timezone: Asia/Shanghai
server:
  host: 127.0.0.1
  port: 18931
agent:
  name: EphemeralTest
  system_prompt_file: null
  skills: []
storage:
  database_url: sqlite+aiosqlite:///{db_path}
  history: database
mcp:
  enabled: false
scheduler:
  enabled: false
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOUDOU_HOME", str(home))
    monkeypatch.setenv("DOUDOU_MODEL_PRIMARY", "scripted:demo")

    from doudou.cli.remote import EphemeralServeProcess

    seen_owned: list[bool] = []
    seen_procs: list[object] = []
    orig_attach = EphemeralServeProcess.attach_or_spawn

    async def tracked_attach(cls, *args, **kwargs):  # type: ignore[no-untyped-def]
        proc = await orig_attach(*args, **kwargs)
        seen_owned.append(proc.owned)
        seen_procs.append(proc._process)
        return proc

    monkeypatch.setattr(EphemeralServeProcess, "attach_or_spawn", classmethod(tracked_attach))

    result = runner.invoke(
        app,
        ["chat", "--model", "scripted:demo", "--config-dir", str(cfg)],
        input="你好\n/tools\n/exit\n",
    )

    assert result.exit_code == 0, result.output
    assert "[offline] 收到你的消息：你好" in result.output
    assert "已装载的工具" in result.output
    assert "再见。" in result.output
    assert "runner.run_finished" not in result.output
    assert seen_owned == [True]
    assert len(seen_procs) == 1
    assert seen_procs[0].poll() is not None  # type: ignore[attr-defined]


def test_threads_command_lists_and_resumes_selected_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``doudou threads`` 应列出历史会话，并允许按编号选中后继续对话。"""
    import asyncio

    from langchain_core.messages import AIMessage, HumanMessage

    from doudou.config.loader import load_settings
    from doudou.storage.database import create_database
    from doudou.storage.history import SqlHistoryStore

    home = tmp_path / "home"
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    home.mkdir()
    db_path = (home / "data" / "doudou.db").as_posix()
    (cfg / "config.yaml").write_text(
        f"""\
runtime:
  log_level: ERROR
  timezone: Asia/Shanghai
server:
  host: 127.0.0.1
  port: 18933
agent:
  name: ThreadsTest
  system_prompt_file: null
  skills: []
storage:
  database_url: sqlite+aiosqlite:///{db_path}
  history: database
mcp:
  enabled: false
scheduler:
  enabled: false
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOUDOU_HOME", str(home))
    monkeypatch.setenv("DOUDOU_MODEL_PRIMARY", "scripted:demo")

    settings = load_settings(config_dir=cfg)

    async def _seed() -> None:
        db = create_database(settings.app.storage)
        await db.create_schema()
        store = SqlHistoryStore(db)
        await store.append(
            "t-older",
            [HumanMessage(content="早些时候的问题"), AIMessage(content="早些时候的回答")],
            channel="cli",
            conversation_id="local",
        )
        await asyncio.sleep(0.02)
        await store.append(
            "t-recent",
            [HumanMessage(content="最近的话题"), AIMessage(content="最近的回答")],
            channel="cli",
            conversation_id="local",
        )
        await db.dispose()

    asyncio.run(_seed())

    listed = runner.invoke(app, ["threads", "--list", "--config-dir", str(cfg)])
    assert listed.exit_code == 0, listed.output
    assert "t-recent" in listed.output
    assert "t-older" in listed.output

    resumed = runner.invoke(
        app,
        ["threads", "--model", "scripted:demo", "--config-dir", str(cfg)],
        input="1\n接着刚才聊\n/exit\n",
    )
    assert resumed.exit_code == 0, resumed.output
    assert "已切换到会话" in resumed.output
    assert "t-recent" in resumed.output
    assert "最近的话题" in resumed.output
    # t-recent 已有 1 条历史 AIMessage，scripted:demo 看到历史后直接进入第 2 步回答，说明确已续接旧上下文
    assert "工具返回结果" in resumed.output
    assert "再见。" in resumed.output

    async def _check_history() -> list[str]:
        db = create_database(settings.app.storage)
        store = SqlHistoryStore(db)
        msgs = await store.load("t-recent")
        await db.dispose()
        return [str(m.content) for m in msgs]

    contents = asyncio.run(_check_history())
    assert "接着刚才聊" in contents


def test_threads_command_uses_inline_picker_on_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """交互式 TTY 下 ``doudou threads`` 应调用行内可搜索选择器。"""
    from collections.abc import Sequence

    from langchain_core.messages import HumanMessage

    from doudou.config.loader import load_settings
    from doudou.gateway.history import ThreadInfo
    from doudou.storage.database import create_database
    from doudou.storage.history import SqlHistoryStore

    home = tmp_path / "home"
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    home.mkdir()
    db_path = (home / "data" / "doudou.db").as_posix()
    (cfg / "config.yaml").write_text(
        f"""\
runtime:
  log_level: ERROR
  timezone: Asia/Shanghai
server:
  host: 127.0.0.1
  port: 18934
agent:
  name: ThreadsTtyTest
  system_prompt_file: null
  skills: []
storage:
  database_url: sqlite+aiosqlite:///{db_path}
  history: database
mcp:
  enabled: false
scheduler:
  enabled: false
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOUDOU_HOME", str(home))
    monkeypatch.setenv("DOUDOU_MODEL_PRIMARY", "scripted:demo")
    settings = load_settings(config_dir=cfg)

    async def _seed() -> None:
        db = create_database(settings.app.storage)
        await db.create_schema()
        await SqlHistoryStore(db).append(
            "t-tty",
            [HumanMessage(content="TTY 历史话题"), AIMessage(content="历史答复")],
            channel="cli",
            conversation_id="local",
        )
        await db.dispose()

    asyncio.run(_seed())

    picked: list[str] = []

    def fake_picker(
        threads: Sequence[ThreadInfo], *, current: str | None = None, timezone_name: str = "UTC"
    ) -> str:
        picked.extend(item.preview for item in threads if item.thread_id == "t-tty")
        return "t-tty"

    monkeypatch.setattr(
        "doudou.cli.main.sys",
        SimpleNamespace(
            stdin=SimpleNamespace(isatty=lambda: True),
            stdout=SimpleNamespace(isatty=lambda: True),
        ),
    )
    monkeypatch.setattr("doudou.channels.cli_threads.select_thread_picker", fake_picker)

    resumed = runner.invoke(
        app,
        ["threads", "--model", "scripted:demo", "--config-dir", str(cfg)],
        input="/exit\n",
    )

    assert resumed.exit_code == 0, resumed.output
    assert picked == ["TTY 历史话题"]
    assert "已切换到会话" in resumed.output
    assert "t-tty" in resumed.output


# --------------------------------------------------------------------------- 单轮对话


def test_ask_runs_tool_then_answers(config_dir: Path) -> None:
    """单轮对话：模型要求调用 now → 真实执行 → 把结果写进答复。"""
    result = invoke(
        "ask",
        "现在几点了？",
        "--model",
        "scripted:demo",
        "--config-dir",
        str(config_dir),
        "--quiet",
    )

    assert result.exit_code == 0  # type: ignore[attr-defined]
    assert "工具返回结果" in result.stdout  # type: ignore[attr-defined]
    assert "CST" in result.stdout  # type: ignore[attr-defined]


def test_ask_without_tool(config_dir: Path) -> None:
    result = invoke(
        "ask",
        "你好",
        "--model",
        "scripted:demo",
        "--config-dir",
        str(config_dir),
        "--quiet",
    )

    assert result.exit_code == 0  # type: ignore[attr-defined]
    assert "[offline] 收到你的消息：你好" in result.stdout  # type: ignore[attr-defined]


@pytest.mark.parametrize("show_reasoning", [False, True])
def test_ask_respects_reasoning_display_config(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, show_reasoning: bool
) -> None:
    monkeypatch.chdir(config_dir.parent)
    monkeypatch.setenv("DOUDOU_HOME", str(config_dir.parent))
    monkeypatch.setenv("DOUDOU_MCP_ENABLED", "false")
    monkeypatch.setenv("DOUDOU_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("DOUDOU_CHANNELS_CLI_SHOW_REASONING", str(show_reasoning).lower())

    def fake_model(*_args: object, **_kwargs: object) -> ScriptedChatModel:
        return ScriptedChatModel(
            steps=[
                AIMessage(content="最终答案", additional_kwargs={"reasoning_content": "先分析问题"})
            ]
        )

    monkeypatch.setattr("doudou.agent.factory.build_model", fake_model)
    result = runner.invoke(
        app, ["ask", "问题", "--model", "scripted:demo", "--config-dir", str(config_dir)]
    )

    assert result.exit_code == 0, result.output
    assert "最终答案" in result.stdout
    assert ("先分析问题" in result.stdout) is show_reasoning
    assert ("思考：" in result.stdout) is show_reasoning


def test_ask_raw_option_prints_plain_text(config_dir: Path) -> None:
    result = invoke(
        "ask",
        "你好",
        "--model",
        "scripted:demo",
        "--config-dir",
        str(config_dir),
        "--raw",
    )

    assert result.exit_code == 0  # type: ignore[attr-defined]
    assert "[offline] 收到你的消息：你好" in result.stdout  # type: ignore[attr-defined]


def test_ask_defaults_log_level_to_warning_unless_explicit(tmp_path: Path) -> None:
    """即使配置里 runtime.log_level=INFO，交互 CLI 默认也应压到 WARNING；显式 --log-level INFO 可恢复。"""
    root = tmp_path / "cfg"
    root.mkdir()
    (root / "config.yaml").write_text(
        CONFIG.replace("log_level: ERROR", "log_level: INFO"),
        encoding="utf-8",
    )

    quiet_logs = invoke("ask", "你好", "--model", "scripted:demo", "--config-dir", str(root))
    assert quiet_logs.exit_code == 0  # type: ignore[attr-defined]
    assert "runner.run_finished" not in quiet_logs.output  # type: ignore[attr-defined]

    verbose_logs = invoke(
        "ask",
        "你好",
        "--model",
        "scripted:demo",
        "--config-dir",
        str(root),
        "--log-level",
        "INFO",
    )
    assert verbose_logs.exit_code == 0  # type: ignore[attr-defined]
    assert "runner.run_finished" in verbose_logs.output  # type: ignore[attr-defined]


def test_ask_stream_and_non_stream_agree(config_dir: Path) -> None:
    """流式与非流式的**答复结构**应当一致。

    刻意不比较完整输出：这个用例问的是「现在几点了」，工具返回真实时间戳，
    两次运行跨过秒边界就会不同 —— 那是个 flaky 断言（确实偶发失败过）。
    """
    common = [
        "ask",
        "现在几点了？",
        "--model",
        "scripted:demo",
        "--config-dir",
        str(config_dir),
        "--quiet",
    ]

    streamed = invoke(*common).stdout  # type: ignore[attr-defined]
    plain = invoke(*common, "--no-stream").stdout  # type: ignore[attr-defined]

    for output in (streamed, plain):
        assert "工具返回结果" in output
        assert "CST" in output
    assert len(streamed.splitlines()) == len(plain.splitlines())


def test_ask_with_image_reaches_model(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_path = tmp_path / "shot.png"
    image_path.write_bytes(PNG_BYTES)
    seen: list[list[BaseMessage]] = []

    def answer(messages: list[BaseMessage]) -> AIMessage:
        seen.append(list(messages))
        return AIMessage(content="图片已收到")

    monkeypatch.setattr(
        "doudou.agent.factory.build_model",
        lambda *_args, **_kwargs: ScriptedChatModel(steps=[answer]),
    )

    result = invoke(
        "ask",
        "这是什么？",
        "--image",
        str(image_path),
        "--model",
        "scripted:demo",
        "--config-dir",
        str(config_dir),
        "--quiet",
    )

    assert result.exit_code == 0, result.output  # type: ignore[attr-defined]
    assert "图片已收到" in result.stdout  # type: ignore[attr-defined]
    assert seen[0][-1].content == [
        {"type": "text", "text": "这是什么？"},
        {"type": "image_url", "image_url": {"url": PNG_URL}},
    ]


def test_ask_with_image_only(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_path = tmp_path / "shot.png"
    image_path.write_bytes(PNG_BYTES)
    seen: list[list[BaseMessage]] = []

    def answer(messages: list[BaseMessage]) -> AIMessage:
        seen.append(list(messages))
        return AIMessage(content="图片已收到")

    monkeypatch.setattr(
        "doudou.agent.factory.build_model",
        lambda *_args, **_kwargs: ScriptedChatModel(steps=[answer]),
    )

    result = invoke(
        "ask",
        "--image",
        str(image_path),
        "--model",
        "scripted:demo",
        "--config-dir",
        str(config_dir),
        "--quiet",
    )

    assert result.exit_code == 0, result.output  # type: ignore[attr-defined]
    assert seen[0][-1].content == [{"type": "image_url", "image_url": {"url": PNG_URL}}]


def test_ask_rejects_missing_image(config_dir: Path, tmp_path: Path) -> None:
    result = invoke(
        "ask",
        "看图",
        "--image",
        str(tmp_path / "missing.png"),
        "--model",
        "scripted:demo",
        "--config-dir",
        str(config_dir),
        "--quiet",
    )

    assert result.exit_code == 2  # type: ignore[attr-defined]
    assert "图片不可用" in result.output  # type: ignore[attr-defined]


def test_ask_requires_text_or_image(config_dir: Path) -> None:
    result = invoke(
        "ask",
        "--model",
        "scripted:demo",
        "--config-dir",
        str(config_dir),
        "--quiet",
    )

    assert result.exit_code == 2  # type: ignore[attr-defined]
    assert "请输入文字或使用 --image" in result.output  # type: ignore[attr-defined]


def test_ask_reports_unusable_model(config_dir: Path) -> None:
    """模型不可用时给出可操作的错误，而不是抛栈。"""
    result = invoke(
        "ask", "你好", "--model", "scripted:unknown-model", "--config-dir", str(config_dir)
    )

    assert result.exit_code == 2  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- 自省


def test_tools_list(config_dir: Path) -> None:
    result = invoke("tools", "list", "--config-dir", str(config_dir))

    assert result.exit_code == 0  # type: ignore[attr-defined]
    assert "now" in result.stdout  # type: ignore[attr-defined]


def test_tools_show_json(config_dir: Path) -> None:
    result = invoke("tools", "show", "now", "--config-dir", str(config_dir))

    assert result.exit_code == 0  # type: ignore[attr-defined]
    payload = json.loads(result.stdout)  # type: ignore[attr-defined]
    assert payload["name"] == "now"
    assert payload["group"] == "clock"


def test_tools_show_unknown_name(config_dir: Path) -> None:
    result = invoke("tools", "show", "nope", "--config-dir", str(config_dir))

    assert result.exit_code == 2  # type: ignore[attr-defined]


def test_tool_inspection_includes_configured_subagents(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """列表和单工具查询应与 Agent 装配一样暴露委派工具。"""
    monkeypatch.setenv("DOUDOU_HOME", str(config_dir.parent))
    monkeypatch.setenv("DOUDOU_MODEL_PRIMARY", "scripted:demo")
    monkeypatch.setenv("DOUDOU_MCP_ENABLED", "false")
    monkeypatch.setenv("DOUDOU_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv(
        "DOUDOU_AGENT_SUBAGENTS",
        json.dumps(
            [{"name": "helper", "description": "测试助手", "prompt": "报告时间", "tools": ["now"]}]
        ),
    )

    listed = invoke("tools", "list", "--no-mcp", "--config-dir", str(config_dir))
    shown = invoke("tools", "show", "task", "--config-dir", str(config_dir))

    assert listed.exit_code == 0, listed.output  # type: ignore[attr-defined]
    assert "task" in listed.stdout  # type: ignore[attr-defined]
    assert shown.exit_code == 0, shown.output  # type: ignore[attr-defined]
    assert json.loads(shown.stdout)["name"] == "task"  # type: ignore[attr-defined]


def test_config_check_succeeds_with_warning(config_dir: Path) -> None:
    """没有模型凭据只告警，不阻塞 —— 用户可以用离线模型继续。"""
    result = invoke("config", "check", "--config-dir", str(config_dir))

    assert result.exit_code == 0  # type: ignore[attr-defined]
    assert "配置合法" in result.stdout  # type: ignore[attr-defined]


def test_config_path_lists_derived_paths(config_dir: Path) -> None:
    result = invoke("config", "path", "--config-dir", str(config_dir))

    assert result.exit_code == 0  # type: ignore[attr-defined]
    assert "root_dir" in result.stdout  # type: ignore[attr-defined]
    assert "mcp_servers" in result.stdout  # type: ignore[attr-defined]


def test_serve_starts_uvicorn(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`serve` 必须真的把 uvicorn 拉起来，且不能覆盖我们的日志配置。

    这里把 ``uvicorn.run`` 换成假实现：真跑起来会一直阻塞（它是个服务器）。
    """
    import uvicorn

    captured: dict[str, object] = {}

    def fake_run(app: str, **kwargs: object) -> None:
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)

    result = invoke("serve", "--config-dir", str(config_dir), "--host", "0.0.0.0", "--port", "9123")

    assert result.exit_code == 0  # type: ignore[attr-defined]
    assert captured["app"] == "doudou.api.app:app"
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 9123
    # 这两项决定日志出口：覆盖 log_config 会丢掉 structlog 配置，
    # 打开 access_log 会和我们的 AccessLogMiddleware 重复输出。
    assert captured["log_config"] is None
    assert captured["access_log"] is False


def test_serve_uses_configured_host_and_port(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不传 --host/--port 时用配置里的值。"""
    import uvicorn

    captured: dict[str, object] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: captured.update(kwargs))

    result = invoke("serve", "--config-dir", str(config_dir))

    assert result.exit_code == 0  # type: ignore[attr-defined]
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8000
