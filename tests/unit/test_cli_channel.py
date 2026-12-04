"""CliChannel Markdown 渲染、块切分与交互边界单元测试。"""

from __future__ import annotations

import asyncio
import io
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.tools import tool
from rich.console import Console
from rich.markdown import Markdown

from doudou.agent.events import RunEvent
from doudou.agent.factory import build_agent
from doudou.agent.messages import MAX_IMAGES, ImageInput
from doudou.agent.testing import ScriptedChatModel
from doudou.channels.cli_channel import (
    CliChannel,
    CliImageError,
    _split_completed_blocks,
    load_image_file,
    print_thread_preview,
)
from doudou.config.loader import Settings
from doudou.gateway.history import ThreadInfo
from doudou.gateway.runner import AgentRunner
from doudou.tools.decorators import annotate
from tests.unit.test_image_input import PNG_BYTES, PNG_URL


def _make_tty_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, width=80, color_system="standard")
    return console, buf


def _make_plain_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=80, color_system=None)
    return console, buf


def _make_idle_channel(settings: Settings, console: Console) -> CliChannel:
    """构造一个不会真正跑模型的通道，用于命令解析测试。"""
    bundle = build_agent(settings, model=ScriptedChatModel(), extra_tools=())
    return CliChannel(AgentRunner(bundle), stream=False, console=console)


# --------------------------------------------------------------------------- 块切分


def test_split_completed_blocks_commits_at_blank_line() -> None:
    committed, tail = _split_completed_blocks("# 标题\n\n第一段\n\n未完结")

    assert committed == "# 标题\n\n第一段\n\n"
    assert tail == "未完结"


def test_split_completed_blocks_never_splits_inside_fence() -> None:
    text = "```python\ndef f():\n\n    return 1\n```\n\n尾段"
    partial = "```python\ndef f():\n\n    return 1"

    assert _split_completed_blocks(partial) == ("", partial)
    committed, tail = _split_completed_blocks(text)
    assert committed == "```python\ndef f():\n\n    return 1\n```\n\n"
    assert tail == "尾段"


def test_split_completed_blocks_ignores_inline_backticks() -> None:
    text = "使用 ```foo``` 示例\n\n下一段"

    committed, tail = _split_completed_blocks(text)

    assert committed == "使用 ```foo``` 示例\n\n"
    assert tail == "下一段"


# --------------------------------------------------------------------------- CliChannel 渲染


@pytest.mark.parametrize("show_reasoning", [False, True])
async def test_cli_reasoning_is_streamed_separately_from_answer(
    settings: Settings, show_reasoning: bool
) -> None:
    model = ScriptedChatModel(
        steps=[
            AIMessage(
                content="最终答案", additional_kwargs={"reasoning_content": "先分析[red]问题"}
            )
        ]
    )
    bundle = build_agent(settings, model=model, tools=[])
    console, buf = _make_plain_console()
    channel = CliChannel(AgentRunner(bundle), console=console, show_reasoning=show_reasoning)

    result = await channel.ask("问题")

    assert result.ok and result.text == "最终答案"
    if show_reasoning:
        assert buf.getvalue() == "思考：\n先分析[red]问题\n最终答案\n"
        assert [event.type for event in result.events].index("reasoning_delta") < [
            event.type for event in result.events
        ].index("text_delta")
    else:
        assert buf.getvalue() == "最终答案\n"
        assert not any(event.type == "reasoning_delta" for event in result.events)
    message = next(m for m in result.messages if isinstance(m, AIMessage))
    assert message.additional_kwargs["reasoning_content"] == "先分析[red]问题"


@pytest.mark.parametrize("stream,echo_text", [(False, True), (True, False)])
async def test_cli_non_stream_and_quiet_do_not_request_reasoning(
    settings: Settings, stream: bool, echo_text: bool
) -> None:
    model = ScriptedChatModel(
        steps=[AIMessage(content="答案", additional_kwargs={"reasoning_content": "思考内容"})]
    )
    console, buf = _make_plain_console()
    channel = CliChannel(
        AgentRunner(build_agent(settings, model=model, tools=[])),
        console=console,
        stream=stream,
        echo_text=echo_text,
    )

    result = await channel.ask("问题")

    assert result.ok and result.text == "答案"
    assert not any(event.type == "reasoning_delta" for event in result.events)
    assert buf.getvalue() == ("答案\n" if echo_text else "")


@pytest.mark.parametrize("terminal", [False, True])
async def test_cli_closes_reasoning_on_tools_answer_and_stream_failure(
    settings: Settings, terminal: bool
) -> None:
    console, buf = _make_tty_console() if terminal else _make_plain_console()
    channel = _make_idle_channel(settings, console)

    async def events() -> AsyncIterator[RunEvent]:
        yield RunEvent.reasoning_delta("计算中", step=1)
        assert channel._state.status is None
        yield RunEvent.tool_call(step=1, name="add", call_id="r1", args={})
        assert not channel._state.reasoning_started
        yield RunEvent.tool_result(step=1, name="add", call_id="r1", result="3")
        yield RunEvent.reasoning_delta("检查结果", step=2)
        yield RunEvent.text_delta("最终答案", step=2)
        assert not channel._state.reasoning_started
        yield RunEvent.reasoning_delta("继续检查", step=2)
        raise RuntimeError("stream failed")

    with pytest.raises(RuntimeError, match="stream failed"):
        await channel._consume(events(), thread_id="reasoning-error")

    assert channel._state.status is None
    assert channel._state.live is None
    assert not channel._state.reasoning_started
    rendered = buf.getvalue()
    assert "计算中" in rendered and "检查结果" in rendered and "继续检查" in rendered
    assert "计算中· 调用工具" not in rendered


async def test_cli_closes_reasoning_on_cancellation(settings: Settings) -> None:
    console, buf = _make_plain_console()
    channel = _make_idle_channel(settings, console)
    waiting = asyncio.Event()

    async def events() -> AsyncIterator[RunEvent]:
        yield RunEvent.reasoning_delta("尚未完成", step=1)
        waiting.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(channel._consume(events(), thread_id="cancel-reasoning"))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not channel._state.reasoning_started
    assert channel._state.status is None and channel._state.live is None
    assert buf.getvalue() == "思考：\n尚未完成\n"


async def test_cli_channel_renders_markdown_on_tty_stream(settings: Settings) -> None:
    model = ScriptedChatModel(
        steps=[
            AIMessage(content="# 标题\n\n这是 **加粗** 内容。\n\n```python\nprint(1)\n```\n\n尾段")
        ]
    )
    bundle = build_agent(settings, model=model, extra_tools=())
    runner = AgentRunner(bundle)
    console, buf = _make_tty_console()
    channel = CliChannel(runner, stream=True, console=console)

    result = await channel.ask("测试")

    assert result.ok
    rendered = buf.getvalue()
    # 经过 rich Markdown 渲染后，原始 Markdown 标记已被转成 ANSI 样式，不再保留原始 ** 与 ```
    assert "**加粗**" not in rendered
    assert "```" not in rendered
    assert "标题" in rendered
    assert "加粗" in rendered
    assert "print" in rendered
    assert "尾段" in rendered


async def test_cli_channel_renders_markdown_on_tty_non_stream(settings: Settings) -> None:
    model = ScriptedChatModel(steps=[AIMessage(content="## 小节\n\n- 条目 **A**")])
    bundle = build_agent(settings, model=model, extra_tools=())
    runner = AgentRunner(bundle)
    console, buf = _make_tty_console()
    channel = CliChannel(runner, stream=False, console=console)

    result = await channel.ask("测试")

    assert result.ok
    rendered = buf.getvalue()
    assert "**A**" not in rendered
    assert "## 小节" not in rendered
    assert "小节" in rendered
    assert "条目" in rendered


async def test_cli_channel_falls_back_to_raw_when_disabled_or_non_tty(
    settings: Settings,
) -> None:
    md = "# 标题\n\n这是 **加粗** 内容。"

    # 1. render_markdown=False（对应 --raw）即使在 TTY 下也保留原始 Markdown
    model_raw = ScriptedChatModel(steps=[AIMessage(content=md)])
    bundle_raw = build_agent(settings, model=model_raw, extra_tools=())
    tty_console, tty_buf = _make_tty_console()
    channel_raw = CliChannel(
        AgentRunner(bundle_raw),
        stream=True,
        console=tty_console,
        render_markdown=False,
    )
    await channel_raw.ask("测试")
    assert "**加粗**" in tty_buf.getvalue()
    assert tty_buf.getvalue().count("# 标题") == 1

    # 2. 非 TTY（重定向/管道/测试捕获）自动回退纯文本
    model_pipe = ScriptedChatModel(steps=[AIMessage(content=md)])
    bundle_pipe = build_agent(settings, model=model_pipe, extra_tools=())
    plain_console, plain_buf = _make_plain_console()
    channel_pipe = CliChannel(
        AgentRunner(bundle_pipe),
        stream=True,
        console=plain_console,
        render_markdown=True,
    )
    await channel_pipe.ask("测试")
    assert "**加粗**" in plain_buf.getvalue()
    assert plain_buf.getvalue().count("# 标题") == 1


async def test_cli_channel_flushes_live_before_tool_call_and_approval(
    settings: Settings,
) -> None:
    """工具调用（及触发 Confirm.ask）之前必须停掉 Live 并固化前置 Markdown 文本。"""
    live_states_at_approval: list[bool] = []

    @tool
    def echo_tool(msg: str) -> str:
        """回显文本。"""
        return f"done:{msg}"

    annotate(echo_tool, group="test", side_effects=True)

    console, buf = _make_tty_console()

    model = ScriptedChatModel(
        steps=[
            AIMessage(
                content="我先**查一下**。",
                tool_calls=[{"id": "call_1", "name": "echo_tool", "args": {"msg": "hi"}}],
            ),
            AIMessage(content="最终结论：**完成**。"),
        ]
    )

    channel_ref: list[CliChannel] = []

    async def approval_hook(_req: object) -> bool:
        # 此时 Live 必须已被停止，避免与交互确认打架
        assert channel_ref
        live_states_at_approval.append(channel_ref[0]._state.live is None)
        return True

    bundle = build_agent(
        settings,
        model=model,
        extra_tools=[echo_tool],
        approval_hook=approval_hook,
    )
    channel = CliChannel(AgentRunner(bundle), stream=True, console=console)
    channel_ref.append(channel)

    result = await channel.ask("执行")

    assert result.ok
    assert live_states_at_approval == [True]
    assert channel._state.live is None
    assert channel._state.status is None
    rendered = buf.getvalue()
    assert "查一下" in rendered
    assert "echo_tool" in rendered
    assert "完成" in rendered
    assert "**查一下**" not in rendered
    assert "**完成**" not in rendered


async def test_cli_channel_stops_live_on_stream_exception(settings: Settings) -> None:
    """事件流中途抛错时也要保证 Live 被停掉，不泄露隐藏光标状态。"""
    model = ScriptedChatModel(steps=[AIMessage(content="ok")])
    bundle = build_agent(settings, model=model, extra_tools=())
    console, _buf = _make_tty_console()
    channel = CliChannel(AgentRunner(bundle), stream=True, console=console)

    async def broken_stream() -> AsyncIterator[RunEvent]:
        yield RunEvent.text_delta("正在生成 **半段**", step=1)
        raise RuntimeError("boom")

    try:
        await channel._consume(broken_stream(), thread_id="t-err")
    except RuntimeError:
        pass

    assert channel._state.live is None
    assert channel._state.status is None


@pytest.mark.parametrize("send_deltas", [True, False])
async def test_cli_channel_stops_live_on_run_end_before_runner_finally(
    settings: Settings,
    send_deltas: bool,
) -> None:
    """收到 run_end 时就必须停掉 Live，避免 runner.finally 打日志时穿插并造成重复输出。"""
    model = ScriptedChatModel(steps=[AIMessage(content="行吧，**起来抖抖毛**。")])
    bundle = build_agent(settings, model=model, extra_tools=())
    console, buf = _make_tty_console()
    channel = CliChannel(AgentRunner(bundle), stream=True, console=console)

    live_at_post_run_end: list[bool] = []

    async def stream_with_post_log() -> AsyncIterator[RunEvent]:
        if send_deltas:
            yield RunEvent.text_delta("行吧，", step=1)
            yield RunEvent.text_delta("**起来抖抖毛**。", step=1)
        yield RunEvent.run_end("行吧，**起来抖抖毛**。", step=1)
        # 模拟 AgentRunner.astream finally 阶段（run_end 之后、迭代器退出之前）
        live_at_post_run_end.append(channel._state.live is None)

    with patch.object(console, "print", wraps=console.print) as printed:
        result = await channel._consume(stream_with_post_log(), thread_id="t-end")
        channel._finish(result)

    assert live_at_post_run_end == [True]
    assert "起来抖抖毛" in buf.getvalue()
    # Rich 的临时预览随平台变化，这里只统计实际固化的 Markdown。
    assert (
        sum(
            bool(call.args) and isinstance(call.args[0], Markdown)
            for call in printed.call_args_list
        )
        == 1
    )


async def test_cli_channel_threads_command_uses_inline_picker(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/threads`` 应用行内选择器切换会话，携带首条摘要，不打印表格。"""
    model = ScriptedChatModel(
        steps=[
            AIMessage(content="收到一"),
            AIMessage(content="收到二"),
            AIMessage(content="收到三"),
        ]
    )
    bundle = build_agent(settings, model=model, extra_tools=())
    runner = AgentRunner(bundle)
    console, buf = _make_plain_console()
    channel = CliChannel(runner, stream=False, console=console)

    await channel.ask("第一条消息")
    tid1 = channel._active_threads["local"]
    await channel._handle_command("/new", conversation_id="local")
    await channel.ask("第二条消息")
    tid2 = channel._active_threads["local"]
    assert tid1 != tid2

    seen: list[tuple[list[ThreadInfo], str | None, str]] = []

    def fake_select(
        threads: list[ThreadInfo],
        *,
        current: str | None = None,
        timezone_name: str = "UTC",
    ) -> str | None:
        seen.append((list(threads), current, timezone_name))
        return tid1

    monkeypatch.setattr(channel, "_prompt_toolkit_available", lambda: True)
    monkeypatch.setattr("doudou.channels.cli_threads.select_thread_picker", fake_select)

    keep_going = await channel._handle_command("/threads", conversation_id="local")
    assert keep_going is True

    threads, current, timezone_name = seen[0]
    by_id = {item.thread_id: item for item in threads}
    assert current == tid2
    assert timezone_name == settings.app.runtime.timezone
    assert by_id[tid1].preview == "第一条消息"
    assert by_id[tid2].preview == "第二条消息"

    output = buf.getvalue()
    assert "历史会话" not in output
    assert "已切换到会话" in output
    assert "第一条消息" in output

    await channel.ask("回到第一条会话")
    hist1 = [str(m.content) for m in await runner.history(tid1)]
    hist2 = [str(m.content) for m in await runner.history(tid2)]
    assert "回到第一条会话" in hist1
    assert "回到第一条会话" not in hist2


async def test_cli_channel_threads_command_cancel_keeps_thread(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消选择器时不应切换当前会话。"""
    model = ScriptedChatModel(steps=[AIMessage(content="收到一"), AIMessage(content="收到二")])
    bundle = build_agent(settings, model=model, extra_tools=())
    runner = AgentRunner(bundle)
    console, buf = _make_plain_console()
    channel = CliChannel(runner, stream=False, console=console)

    await channel.ask("第一条消息")
    await channel._handle_command("/new", conversation_id="local")
    await channel.ask("第二条消息")
    tid2 = channel._active_threads["local"]

    monkeypatch.setattr(channel, "_prompt_toolkit_available", lambda: True)
    monkeypatch.setattr(
        "doudou.channels.cli_threads.select_thread_picker",
        lambda _threads, *, current=None, timezone_name="UTC": None,
    )

    assert await channel._handle_command("/threads", conversation_id="local") is True

    assert channel._active_threads["local"] == tid2
    assert "已切换到会话" not in buf.getvalue()


async def test_cli_channel_help_lists_commands(settings: Settings) -> None:
    console, buf = _make_plain_console()
    channel = _make_idle_channel(settings, console)

    assert await channel._handle_command("/help", conversation_id="local") is True

    output = buf.getvalue()
    assert "可用命令" in output
    for name in ("/new", "/threads", "/image", "/tools", "/reasoning", "/help", "/exit", "/quit"):
        assert name in output
    assert "直接输入内容即向助手提问" in output


async def test_reasoning_command_controls_subsequent_repl_turns(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """命令仅切换当前客户端展示；不作为用户消息送给模型，也不改变模型历史回传。"""
    model = ScriptedChatModel(
        steps=[
            AIMessage(
                content=f"答案{index}", additional_kwargs={"reasoning_content": f"推理{index}"}
            )
            for index in range(1, 4)
        ]
    )
    console, buf = _make_plain_console()
    runner = AgentRunner(build_agent(settings, model=model, tools=[]))
    channel = CliChannel(runner, console=console, show_reasoning=False)
    commands = iter(
        ["/reasoning ON", "问题1", "/reasoning off", "问题2", "/reasoning", "问题3", "/exit"]
    )

    async def read_line() -> str:
        return next(commands)

    monkeypatch.setattr(channel, "_read_line", read_line)
    await channel.repl()

    output = buf.getvalue()
    assert "推理1" in output and "推理2" not in output and "推理3" in output
    assert all(f"答案{index}" in output for index in range(1, 4))
    assert output.count("思考展示已开启") == 2
    assert output.count("思考展示已关闭") == 1
    history = await runner.history(channel._active_threads["local"])
    assert [m.content for m in history if isinstance(m, HumanMessage)] == [
        "问题1",
        "问题2",
        "问题3",
    ]
    assert [
        m.additional_kwargs["reasoning_content"] for m in history if isinstance(m, AIMessage)
    ] == [
        "推理1",
        "推理2",
        "推理3",
    ]


@pytest.mark.parametrize("initial", [False, True])
async def test_reasoning_command_toggle_and_invalid_arguments(
    settings: Settings, initial: bool
) -> None:
    console, buf = _make_plain_console()
    channel = _make_idle_channel(settings, console)
    channel.show_reasoning = initial

    for command in ("/reasoning invalid", "/reasoning on off"):
        assert await channel._handle_command(command, conversation_id="local") is True
        assert channel.show_reasoning is initial
    assert "用法：/reasoning" in buf.getvalue()
    assert await channel._handle_command("/reasoning", conversation_id="local") is True
    assert channel.show_reasoning is not initial


@pytest.mark.parametrize("command", ["/", "/i", "/im"])
async def test_cli_channel_incomplete_command_is_unknown(settings: Settings, command: str) -> None:
    """未完成的命令按未知命令处理，不打印命令候选表。"""
    console, buf = _make_plain_console()
    channel = _make_idle_channel(settings, console)

    assert await channel._handle_command(command, conversation_id="local") is True

    output = buf.getvalue()
    assert "未知命令" in output
    assert "直接输入内容即向助手提问" not in output


async def test_cli_channel_read_line_prefers_prompt_toolkit(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    console, _buf = _make_plain_console()
    channel = _make_idle_channel(settings, console)
    monkeypatch.setattr(
        "doudou.channels.cli_channel.sys",
        SimpleNamespace(
            stdin=SimpleNamespace(isatty=lambda: True),
            stdout=SimpleNamespace(isatty=lambda: True),
        ),
    )

    class FakeSession:
        def prompt(self) -> str:
            return "来自补全输入"

    monkeypatch.setattr(channel, "_get_prompt_session", lambda: FakeSession())

    assert await channel._read_line() == "来自补全输入"


async def test_cli_channel_read_line_falls_back_when_prompt_toolkit_fails(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    console, _buf = _make_plain_console()
    channel = _make_idle_channel(settings, console)
    monkeypatch.setattr(
        "doudou.channels.cli_channel.sys",
        SimpleNamespace(
            stdin=SimpleNamespace(isatty=lambda: True),
            stdout=SimpleNamespace(isatty=lambda: True),
        ),
    )
    monkeypatch.setattr(console, "input", lambda _prompt="": "回退输入")

    def broken() -> object:
        raise RuntimeError("no console")

    monkeypatch.setattr(channel, "_get_prompt_session", broken)

    assert await channel._read_line() == "回退输入"
    assert channel._prompt_toolkit_disabled is True


async def test_cli_channel_stops_thinking_status_before_approval_and_on_end(
    settings: Settings,
) -> None:
    """等待模型期间开启 thinking status，进入工具确认前与结束时必须清理干净。"""

    @tool
    def echo_tool(msg: str) -> str:
        """回显文本。"""
        return f"ok:{msg}"

    annotate(echo_tool, group="test", side_effects=True)
    console, _buf = _make_tty_console()

    model = ScriptedChatModel(
        steps=[
            AIMessage(
                content="",
                tool_calls=[{"id": "call_1", "name": "echo_tool", "args": {"msg": "hi"}}],
            ),
            AIMessage(content="处理完成。"),
        ]
    )

    channel_ref: list[CliChannel] = []
    status_at_approval: list[bool] = []
    status_seen_during_stream: list[bool] = []

    async def approval_hook(_req: object) -> bool:
        status_at_approval.append(channel_ref[0]._state.status is None)
        return True

    bundle = build_agent(
        settings, model=model, extra_tools=[echo_tool], approval_hook=approval_hook
    )
    runner = AgentRunner(bundle)
    channel = CliChannel(runner, stream=True, console=console)
    channel_ref.append(channel)

    original_render = channel._render

    def spy_render(event: RunEvent) -> None:
        if event.type == "run_start":
            status_seen_during_stream.append(channel._state.status is not None)
        original_render(event)

    channel._render = spy_render  # type: ignore[method-assign]
    result = await channel.ask("测试等待状态")

    assert result.ok
    assert status_seen_during_stream == [True]
    assert status_at_approval == [True]
    assert channel._state.status is None
    assert channel._state.live is None


# --------------------------------------------------------------------------- 图片输入


async def test_cli_channel_ask_forwards_images(settings: Settings) -> None:
    seen: list[list[BaseMessage]] = []

    def answer(messages: list[BaseMessage]) -> AIMessage:
        seen.append(list(messages))
        return AIMessage(content="已收到图片")

    bundle = build_agent(settings, model=ScriptedChatModel(steps=[answer]), extra_tools=())
    channel = CliChannel(AgentRunner(bundle), stream=False, console=_make_plain_console()[0])
    image = ImageInput.from_bytes(PNG_BYTES)

    result = await channel.ask("请看这张图", images=[image])

    assert result.ok
    assert seen[0][-1].content == [
        {"type": "text", "text": "请看这张图"},
        {"type": "image_url", "image_url": {"url": PNG_URL}},
    ]


async def test_cli_channel_repl_attaches_images_to_next_message(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_path = tmp_path / "shot.png"
    image_path.write_bytes(PNG_BYTES)
    seen: list[list[BaseMessage]] = []

    def answer(messages: list[BaseMessage]) -> AIMessage:
        seen.append(list(messages))
        return AIMessage(content="收到")

    bundle = build_agent(settings, model=ScriptedChatModel(steps=[answer, answer]), extra_tools=())
    console, _buf = _make_plain_console()
    channel = CliChannel(AgentRunner(bundle), stream=False, console=console)

    inputs = iter(
        [
            f'/image "{image_path}"',
            "请描述这张图",
            f"/image {image_path}",
            "",
            "/exit",
        ]
    )
    monkeypatch.setattr(console, "input", lambda _prompt="": next(inputs))

    await channel.repl()

    assert len(seen) == 2
    assert seen[0][-1].content == [
        {"type": "text", "text": "请描述这张图"},
        {"type": "image_url", "image_url": {"url": PNG_URL}},
    ]
    # 第二条是纯图片消息：直接回车也应发送。
    assert seen[1][-1].content == [{"type": "image_url", "image_url": {"url": PNG_URL}}]
    assert channel._pending_images == []


async def test_cli_channel_image_command_rejects_more_than_max(
    settings: Settings, tmp_path: Path
) -> None:
    image_path = tmp_path / "shot.png"
    image_path.write_bytes(PNG_BYTES)
    console, buf = _make_plain_console()
    channel = CliChannel(
        AgentRunner(build_agent(settings, model=ScriptedChatModel(), extra_tools=())),
        stream=False,
        console=console,
    )

    for _ in range(MAX_IMAGES):
        assert await channel._handle_command(f"/image {image_path}", conversation_id="local")
    assert len(channel._pending_images) == MAX_IMAGES

    assert await channel._handle_command(f"/image {image_path}", conversation_id="local")
    assert len(channel._pending_images) == MAX_IMAGES
    assert "最多支持 4 张" in buf.getvalue()


async def test_load_image_file_rejects_missing_and_non_image(tmp_path: Path) -> None:
    from doudou.channels.cli_channel import load_image_files

    with pytest.raises(CliImageError, match="无法读取"):
        await load_image_file(tmp_path / "missing.png")

    text_file = tmp_path / "not-image.txt"
    text_file.write_text("不是图片", encoding="utf-8")
    with pytest.raises(CliImageError, match="格式"):
        await load_image_file(text_file)

    with pytest.raises(CliImageError, match="最多支持"):
        await load_image_files([text_file] * (MAX_IMAGES + 1))


def test_print_thread_preview_marks_image_only_turn() -> None:
    console, buf = _make_plain_console()

    print_thread_preview(
        console,
        [HumanMessage(content=[{"type": "image_url", "image_url": {"url": PNG_URL}}])],
    )

    assert "[图片×1]" in buf.getvalue()


# --------------------------------------------------------------------------- Esc 中断


def _build_stream_model(stream_fn):  # type: ignore[no-untyped-def]
    """构造支持 ``bind_tools`` 的异步流式替身模型，便于测试中途取消与异常透传。"""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.outputs import ChatGeneration, ChatResult

    class _StreamFnModel(BaseChatModel):
        calls: int = 0

        @property
        def _llm_type(self) -> str:
            return "esc-interrupt-test"

        def bind_tools(self, tools, **kwargs):  # type: ignore[no-untyped-def]
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[no-untyped-def]
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

        async def _astream(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[no-untyped-def]
            self.calls += 1
            async for chunk in stream_fn(self.calls):
                yield chunk

    return _StreamFnModel()


async def test_cli_channel_esc_interrupts_stream_flushes_markdown_and_keeps_thread(
    settings: Settings,
) -> None:
    """运行期按 Esc 应中止本轮、刷出半截正文，并保留同一会话供下一轮继续提问。"""
    from langchain_core.outputs import ChatGenerationChunk

    chunk_sent = asyncio.Event()
    escape_ready = False

    async def stream_turn(call_idx: int):  # type: ignore[no-untyped-def]
        nonlocal escape_ready
        if call_idx == 1:
            yield ChatGenerationChunk(message=AIMessageChunk(content="先输出**前半段**"))
            chunk_sent.set()
            escape_ready = True
            await asyncio.sleep(10)
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content="继续同一会话的答复"))

    model = _build_stream_model(stream_turn)
    bundle = build_agent(settings, model=model, extra_tools=())
    runner = AgentRunner(bundle)
    console, buf = _make_tty_console()

    channel = CliChannel(
        runner,
        stream=True,
        console=console,
        escape_poller=lambda: escape_ready,
    )

    result = await channel.ask("第一轮问题")

    assert chunk_sent.is_set()
    assert not result.ok
    assert result.error == "运行已中断（Esc）"
    rendered = buf.getvalue()
    assert "前半段" in rendered
    assert "已按 Esc 中断本轮运行" in rendered
    assert channel._state.live is None
    assert channel._state.status is None

    tid = channel._active_threads["local"]
    assert tid
    history = await runner.history(tid)
    assert [str(msg.content) for msg in history] == ["第一轮问题"]

    escape_ready = False
    follow_up = await channel.ask("第二轮问题")
    assert follow_up.ok
    assert channel._active_threads["local"] == tid
    assert "继续同一会话的答复" in buf.getvalue()


async def test_cli_channel_repl_recovers_on_esc_and_continues_same_thread(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REPL 中按 Esc 中断一轮后应留在会话中等待下一条输入，而不是退出程序。"""
    from langchain_core.outputs import ChatGenerationChunk

    escape_ready = False

    async def stream_turn(call_idx: int):  # type: ignore[no-untyped-def]
        nonlocal escape_ready
        if call_idx == 1:
            yield ChatGenerationChunk(message=AIMessageChunk(content="半截回复"))
            escape_ready = True
            await asyncio.sleep(10)
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content="第二轮顺利完成"))

    bundle = build_agent(settings, model=_build_stream_model(stream_turn), extra_tools=())
    runner = AgentRunner(bundle)
    console, buf = _make_tty_console()

    def poll() -> bool:
        nonlocal escape_ready
        if escape_ready:
            escape_ready = False
            return True
        return False

    channel = CliChannel(runner, stream=True, console=console, escape_poller=poll)
    inputs = iter(["先写长文", "改写短句", "/exit"])
    monkeypatch.setattr(console, "input", lambda _prompt="": next(inputs))

    await channel.repl()

    rendered = buf.getvalue()
    assert "已按 Esc 中断本轮运行" in rendered
    assert "第二轮顺利完成" in rendered
    assert "再见" in rendered
    history = await runner.history(channel._active_threads["local"])
    assert [str(msg.content) for msg in history] == ["先写长文", "改写短句", "第二轮顺利完成"]


async def test_cli_channel_ctrl_c_not_treated_as_turn_interrupt(
    settings: Settings,
) -> None:
    """Ctrl+C（KeyboardInterrupt）不作为本轮打断，必须照常外抛并清理界面状态。"""

    async def stream_turn(_call_idx: int):  # type: ignore[no-untyped-def]
        raise KeyboardInterrupt
        if False:  # pragma: no cover
            yield None

    bundle = build_agent(settings, model=_build_stream_model(stream_turn), extra_tools=())
    console, _ = _make_tty_console()
    channel = CliChannel(AgentRunner(bundle), stream=True, console=console)

    with pytest.raises(KeyboardInterrupt):
        await channel.ask("触发中断")

    assert channel._state.live is None
    assert channel._state.status is None


async def test_make_approval_hook_suspends_escape_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Confirm.ask 期间必须暂停并随后恢复 Esc 监听器，避免抢占 stdin。"""
    from doudou.agent.react import ToolApprovalRequest
    from doudou.channels.cli_channel import (
        _ACTIVE_ESCAPE_MONITORS,
        _EscapeMonitor,
        make_approval_hook,
    )

    console, _ = _make_plain_console()
    events: list[str] = []

    class SpySession:
        def activate(self) -> None:
            events.append("activate")

        def deactivate(self) -> None:
            events.append("deactivate")

        def poll_escape(self) -> bool:
            return False

    monitor = _EscapeMonitor(SpySession())
    monitor.start()
    _ACTIVE_ESCAPE_MONITORS[console] = monitor

    def fake_confirm(*_args: object, **_kwargs: object) -> bool:
        events.append("confirm")
        return True

    monkeypatch.setattr("doudou.channels.cli_channel.Confirm.ask", fake_confirm)

    try:
        hook = make_approval_hook(console)
        ok = await hook(
            ToolApprovalRequest(tool_name="workspace_write", args={}, step=1, call_id="c1")
        )
    finally:
        _ACTIVE_ESCAPE_MONITORS.pop(console, None)
        monitor.stop()

    assert ok is True
    assert events == ["activate", "deactivate", "confirm", "activate", "deactivate"]


def test_win32_escape_session_ignores_ctrl_c_and_escape_sequences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Win32 检测器应忽略 Ctrl+C、方向键及 VT 序列，仅在独立 Esc 时返回 True。"""
    from doudou.channels.cli_channel import _Win32EscapeSession

    keys: list[str] = []
    fake_msvcrt = SimpleNamespace(
        kbhit=lambda: bool(keys),
        getwch=lambda: keys.pop(0),
    )
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr("doudou.channels.cli_channel.time.sleep", lambda _s: None)

    session = _Win32EscapeSession()

    # Ctrl+C (\x03)、普通字符与扩展方向键 (\xe0 H) 都不得触发中断
    keys[:] = ["\x03", "a", "\xe0", "H"]
    assert session.poll_escape() is False
    assert keys == []

    # VT 转义序列（如 \x1b[A）排空后不得误触发
    keys[:] = ["\x1b", "[", "A"]
    assert session.poll_escape() is False
    assert keys == []

    # 独立 Esc 立即返回 True
    keys[:] = ["\x1b"]
    assert session.poll_escape() is True


async def test_cli_channel_esc_interrupts_non_stream_turn(settings: Settings) -> None:
    """关闭流式输出（--no-stream）时，运行中按 Esc 同样可中断当前轮并保留线程。"""
    started = asyncio.Event()

    async def slow_stream(_call_idx: int):  # type: ignore[no-untyped-def]
        started.set()
        await asyncio.sleep(10)
        if False:  # pragma: no cover
            yield None

    bundle = build_agent(settings, model=_build_stream_model(slow_stream), extra_tools=())
    console, buf = _make_tty_console()
    channel = CliChannel(
        AgentRunner(bundle),
        stream=False,
        console=console,
        escape_poller=lambda: started.is_set(),
    )

    result = await channel.ask("非流式打断")

    assert not result.ok
    assert result.error == "运行已中断（Esc）"
    assert "已按 Esc 中断本轮运行" in buf.getvalue()
    assert channel._active_threads["local"]
