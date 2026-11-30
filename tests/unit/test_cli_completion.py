"""REPL 斜杠命令补全菜单测试。"""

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
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.layout import walk
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
from prompt_toolkit.output import DummyOutput

from doudou.channels.cli_completion import (
    PROMPT_STYLE,
    SlashCommandCompleter,
    attach_command_menu,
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


def test_image_argument_completes_paths_even_with_extra_spaces(tmp_path: Path) -> None:
    target = tmp_path / "shot.png"
    target.write_bytes(b"png")
    completer = SlashCommandCompleter(COMMANDS)

    for prefix in ("/image ", "/image   "):
        typed = f"{prefix}{(tmp_path / 'sh').as_posix()}"
        completions = _complete(completer, typed)
        assert any((typed + item).endswith("shot.png") for item in completions), completions


def test_other_commands_do_not_complete_paths(tmp_path: Path) -> None:
    completer = SlashCommandCompleter(COMMANDS)

    assert _complete(completer, f"/threads {tmp_path.as_posix()}/") == []


def test_custom_command_menu_replaces_native_floats_above_prompt() -> None:
    """自定义命令菜单应取代原生 CompletionsMenu 浮层，挂在输入行上方。"""
    with create_pipe_input() as pipe:
        session: PromptSession[str] = PromptSession(
            message="> ",
            completer=SlashCommandCompleter(COMMANDS),
            complete_while_typing=True,
            input=pipe,
            output=DummyOutput(),
            style=PROMPT_STYLE,
        )
        attach_command_menu(session)

        containers = list(walk(session.layout.container))
        main_body = next(
            item.content
            for item in containers
            if isinstance(item, FloatContainer) and isinstance(item.content, HSplit)
        )

    assert session.reserve_space_for_menu == 0
    assert isinstance(main_body.children[0], ConditionalContainer)
    menu_box = main_body.children[0].content
    assert isinstance(menu_box, HSplit)
    assert isinstance(menu_box.children[1], Window)
    assert isinstance(menu_box.children[1].content, FormattedTextControl)
    assert not any(
        isinstance(floating.content, (CompletionsMenu, MultiColumnCompletionsMenu))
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


async def _run_session(typed: str, tail_keys: str, *, wait_menu: bool = True) -> str:
    with create_pipe_input() as pipe:
        session: PromptSession[str] = PromptSession(
            message="> ",
            completer=SlashCommandCompleter(COMMANDS),
            complete_while_typing=True,
            input=pipe,
            output=DummyOutput(),
            style=PROMPT_STYLE,
        )
        attach_command_menu(session)
        task = asyncio.create_task(session.prompt_async())
        try:
            await asyncio.sleep(0)
            pipe.send_text(typed)
            if wait_menu:
                await _wait_for(
                    lambda: (
                        session.default_buffer.complete_state is not None
                        and bool(session.default_buffer.complete_state.completions)
                    )
                )
            else:
                await _wait_for(lambda: session.default_buffer.text == typed)
            pipe.send_text(tail_keys)
            return await asyncio.wait_for(task, 3)
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass


async def test_enter_accepts_first_highlighted_command() -> None:
    """默认高亮首项：输入前缀直接回车执行首条候选，方向键可切到下一条。"""
    assert await _run_session("/t", "\r") == "/threads"
    assert await _run_session("/t", "\x1b[B\r") == "/tools"


async def test_path_command_appends_space_before_submit() -> None:
    """选中 /image 前缀按 Enter 应补全成 '/image ' 便于继续输路径；完整输入再按 Enter 可提交。"""
    assert await _run_session("/im", "\r\r") == "/image "
    assert await _run_session("/image", "\r", wait_menu=False) == "/image"


async def test_tab_completes_without_submitting() -> None:
    """按 Tab 仅补全命令行，等待用户确认或继续补充参数。"""
    assert await _run_session("/t", "\t\r") == "/threads"
    assert await _run_session("/im", "\tclear\r") == "/image clear"


async def test_escape_dismisses_command_menu() -> None:
    """按 Esc 仅收起命令菜单，保留已输入前缀继续编辑或提交。"""
    assert await _run_session("/t", "\x1bh\r") == "/th"
