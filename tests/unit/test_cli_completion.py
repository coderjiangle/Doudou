"""REPL 斜杠命令补全器测试。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    FloatContainer,
    HSplit,
    VSplit,
    Window,
)
from prompt_toolkit.layout.layout import walk
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.output import DummyOutput

from doudou.channels.cli_completion import (
    PROMPT_STYLE,
    SlashCommandCompleter,
    add_completion_border,
    build_key_bindings,
)

COMMANDS = (
    ("/new", "开启新会话"),
    ("/threads", "查看历史会话"),
    ("/image", "附加本地图片"),
    ("/tools", "列出工具"),
    ("/help", "显示帮助"),
    ("/exit", "退出"),
)


def _complete(completer: SlashCommandCompleter, text: str) -> list[str]:
    return [
        completion.text for completion in completer.get_completions(Document(text), CompleteEvent())
    ]


def test_slash_lists_all_commands() -> None:
    completer = SlashCommandCompleter(COMMANDS)

    assert _complete(completer, "/") == [
        "/new",
        "/threads",
        "/image",
        "/tools",
        "/help",
        "/exit",
    ]


def test_prefix_filters_commands() -> None:
    completer = SlashCommandCompleter(COMMANDS)

    assert _complete(completer, "/t") == ["/threads", "/tools"]
    assert _complete(completer, "/th") == ["/threads"]
    assert _complete(completer, "/image") == ["/image"]


def test_non_slash_text_has_no_completions() -> None:
    completer = SlashCommandCompleter(COMMANDS)

    assert _complete(completer, "") == []
    assert _complete(completer, "你好") == []


def test_image_argument_completes_paths(tmp_path: Path) -> None:
    target = tmp_path / "shot.png"
    target.write_bytes(b"png")
    completer = SlashCommandCompleter(COMMANDS)
    typed = f"/image {(tmp_path / 'sh').as_posix()}"

    completions = _complete(completer, typed)

    assert any((typed + item).endswith("shot.png") for item in completions), completions


def test_other_commands_do_not_complete_paths(tmp_path: Path) -> None:
    completer = SlashCommandCompleter(COMMANDS)

    assert _complete(completer, f"/threads {tmp_path.as_posix()}/") == []


def test_completion_menu_gets_border_and_sits_above_prompt() -> None:
    """补全菜单应移到输入行上方，被 Frame 包裹，且不再作为浮层。"""
    with create_pipe_input() as pipe:
        session: PromptSession[str] = PromptSession(
            message="> ",
            completer=SlashCommandCompleter(COMMANDS),
            complete_while_typing=True,
            input=pipe,
            output=DummyOutput(),
            style=PROMPT_STYLE,
        )
        add_completion_border(session)

        containers = list(walk(session.layout.container))
        border_windows = [
            item
            for item in containers
            if isinstance(item, Window) and "frame.border" in str(item.style)
        ]
        main_body = next(
            item.content
            for item in containers
            if isinstance(item, FloatContainer) and isinstance(item.content, HSplit)
        )

    assert border_windows
    assert isinstance(main_body.children[0], ConditionalContainer)
    assert isinstance(main_body.children[0].content, VSplit)
    assert not any(
        isinstance(floating.content, CompletionsMenu)
        for item in containers
        if isinstance(item, FloatContainer)
        for floating in item.floats
    )


async def _wait_for(predicate: Callable[[], bool], *, max_wait: float = 2.0) -> None:
    """等待 prompt_toolkit 后台补全刷新，最多 ``max_wait`` 秒。"""
    for _ in range(int(max_wait / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("completion menu did not settle")


async def test_enter_accepts_selected_completion() -> None:
    """方向键选中候选后，Enter 应该执行选中的命令而不是原始前缀。"""
    with create_pipe_input() as pipe:
        session: PromptSession[str] = PromptSession(
            message="> ",
            completer=SlashCommandCompleter(COMMANDS),
            complete_while_typing=True,
            key_bindings=build_key_bindings(),
            input=pipe,
            output=DummyOutput(),
        )
        task = asyncio.create_task(session.prompt_async())
        try:
            await asyncio.sleep(0)
            pipe.send_text("/t")
            await _wait_for(
                lambda: (
                    session.default_buffer.complete_state is not None
                    and len(session.default_buffer.complete_state.completions) == 2
                )
            )

            pipe.send_text("\x1b[B")
            await _wait_for(
                lambda: (
                    session.default_buffer.complete_state is not None
                    and session.default_buffer.complete_state.current_completion is not None
                )
            )
            pipe.send_text("\r")

            assert await asyncio.wait_for(task, 3) == "/threads"
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
