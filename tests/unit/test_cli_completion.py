"""REPL 斜杠命令补全菜单测试。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.keys import Keys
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
from prompt_toolkit.output.vt100 import Vt100_Output

from doudou.channels.cli_completion import (
    PROMPT_STYLE,
    SlashCommandCompleter,
    _is_win32_shift_enter,
    _ShiftEnterInput,
    attach_command_menu,
)

COMMANDS = (
    ("/new", "开启新会话"),
    ("/threads", "查看历史会话"),
    ("/image", "附加本地图片"),
    ("/tools", "列出工具"),
    ("/reasoning", "开关思考展示"),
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
        "/reasoning",
        "/help",
        "/exit",
    ]


def test_prefix_filters_commands() -> None:
    completer = SlashCommandCompleter(COMMANDS)

    assert _complete(completer, "/t") == ["/threads", "/tools"]
    assert _complete(completer, "/th") == ["/threads"]
    assert _complete(completer, "/image") == ["/image"]
    assert _complete(completer, "/rea") == ["/reasoning"]


def test_non_slash_text_has_no_completions() -> None:
    completer = SlashCommandCompleter(COMMANDS)

    assert _complete(completer, "") == []
    assert _complete(completer, "你好") == []
    assert _complete(completer, "/help\n第二行") == []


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


@pytest.mark.parametrize(
    "shift_enter",
    ["\x1b[13;2u", "\x1b[13;2:1u", "\x1b[27;2;13~"],
)
async def test_shift_enter_inserts_newline_instead_of_submitting(shift_enter: str) -> None:
    """Shift+Enter（CSI u 与 modifyOtherKeys）只换行不提交，最后普通 Enter 一并发送。"""
    result = await _run_session("第一行", f"{shift_enter}第二行\x1b[13;2:3u\r", wait_menu=False)
    assert result == "第一行\n第二行"


async def test_shift_enter_closes_slash_menu_and_inserts_newline() -> None:
    """命令菜单展开时按 Shift+Enter 应取消补全并换行，不误触发命令提交。"""
    result = await _run_session("/t", "\x1b[13;2u第二行\r")
    assert result == "/t\n第二行"


def test_shift_enter_input_decodes_kitty_ctrl_c_esc_and_enter() -> None:
    """启用 Kitty 标志后，CSI u 形式的 Ctrl+C、Esc 与普通 Enter 应准确还原为对应按键。"""
    with create_pipe_input() as pipe:
        wrapped = _ShiftEnterInput(pipe)
        pipe.send_text("\x1b[99;5u\x1b[27u\x1b[13u")
        assert wrapped.read_keys() == [
            KeyPress(Keys.ControlC, "\x03"),
            KeyPress(Keys.Escape, "\x1b"),
            KeyPress(Keys.ControlM, "\r"),
        ]


def test_shift_enter_input_handles_split_csi_u_and_vt_protocol() -> None:
    """拆包的 CSI u 序列应在后续分片到达时拼回；VT 输出端应成对启用与关闭协议。"""
    import io

    out_buf = io.StringIO()
    vt_out = Vt100_Output(out_buf, lambda: Size(24, 80))

    with create_pipe_input() as pipe:
        wrapped = _ShiftEnterInput(pipe, output=vt_out)
        with wrapped.raw_mode():
            pipe.send_text("\x1b[13;")
            assert wrapped.read_keys() == []
            pipe.send_text("2u")
            assert wrapped.read_keys() == [
                KeyPress(Keys.Escape, ""),
                KeyPress(Keys.ControlJ, "\n"),
            ]

    rendered = out_buf.getvalue()
    assert "\x1b[>4;1m\x1b[>1u" in rendered
    assert "\x1b[<u\x1b[>4m" in rendered


def test_win32_shift_enter_record_detection_and_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows 控制台下 SHIFT_PRESSED + VK_RETURN 应识别为 Shift+Enter 且退出 raw_mode 后还原。"""
    assert _is_win32_shift_enter(
        SimpleNamespace(KeyDown=True, VirtualKeyCode=0x0D, ControlKeyState=0x10)
    )
    assert not _is_win32_shift_enter(
        SimpleNamespace(KeyDown=True, VirtualKeyCode=0x0D, ControlKeyState=0x00)
    )
    assert not _is_win32_shift_enter(
        SimpleNamespace(KeyDown=True, VirtualKeyCode=0x0D, ControlKeyState=0x18)
    )

    from contextlib import nullcontext

    class FakeReader:
        def _event_to_key_presses(self, ev: Any) -> list[KeyPress]:
            return [KeyPress(Keys.ControlM, "\r")]

    class FakeWin32Input:
        closed = False

        def __init__(self) -> None:
            self.console_input_reader = FakeReader()

        def fileno(self) -> int:
            return 0

        def typeahead_hash(self) -> str:
            return "fake"

        def read_keys(self) -> list[KeyPress]:
            return []

        def flush_keys(self) -> list[KeyPress]:
            return []

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

        def raw_mode(self) -> Any:
            return nullcontext()

        def cooked_mode(self) -> Any:
            return nullcontext()

        def attach(self, _cb: Any) -> Any:
            return nullcontext()

        def detach(self) -> Any:
            return nullcontext()

    monkeypatch.setattr("doudou.channels.cli_completion.sys.platform", "win32")
    fake = FakeWin32Input()
    orig = fake.console_input_reader._event_to_key_presses
    wrapped = _ShiftEnterInput(fake)  # type: ignore[arg-type]
    with wrapped.raw_mode():
        shift_ev = SimpleNamespace(KeyDown=True, VirtualKeyCode=0x0D, ControlKeyState=0x10)
        plain_ev = SimpleNamespace(KeyDown=True, VirtualKeyCode=0x0D, ControlKeyState=0x00)
        assert fake.console_input_reader._event_to_key_presses(shift_ev) == [
            KeyPress(Keys.Escape, ""),
            KeyPress(Keys.ControlJ, "\n"),
        ]
        assert fake.console_input_reader._event_to_key_presses(plain_ev) == [
            KeyPress(Keys.ControlM, "\r")
        ]
    assert fake.console_input_reader._event_to_key_presses == orig
