"""prompt_toolkit 斜杠命令菜单与路径补全（无阻塞、透明底、自定义行内渲染）。"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, PathCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, has_focus, is_done
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.input.base import Input
from prompt_toolkit.key_binding import KeyBindings, KeyPress, KeyPressEvent, merge_key_bindings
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
from prompt_toolkit.output.base import Output
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

#: 菜单最多同时显示多少行（超出后滚动提示，避免顶高输入区）。
MAX_VISIBLE_COMMANDS = 8

_VK_RETURN = 0x0D
_WIN32_SHIFT_PRESSED = 0x0010
_WIN32_CTRL_OR_ALT_MASK = 0x000F
_CSI_U_CHARS = frozenset("0123456789;:")
_MODIFY_OTHER_KEYS_NEWLINE = frozenset({"\x1b[27;2;13~", "\x1b[27;5;13~", "\x1b[27;6;13~"})
_CTRL_LETTER_KEYS: dict[str, Keys] = {ch: Keys(f"c-{ch}") for ch in "abcdefghijklmnopqrstuvwxyz"}

#: 透明底适配用户浅色/深色终端，用青色突出选中命令，与 ``你 ›`` 呼应。
PROMPT_STYLE = Style.from_dict(
    {
        "prompt-continuation": "ansibrightblack",
        "command-menu.border": "fg:ansibrightblack",
        "command-menu.pointer": "ansicyan bold",
        "command-menu.command": "bold",
        "command-menu.command.current": "ansicyan bold",
        "command-menu.description": "ansibrightblack",
        "command-menu.description.current": "",
        "command-menu.hint": "ansibrightblack italic",
    }
)


class SlashCommandCompleter(Completer):
    """为交互式 REPL 提供 ``/`` 命令与 ``/image`` 路径补全。

    ``complete_while_typing`` 打开后，输入 ``/`` 就会弹出全部命令；
    继续输入会按前缀过滤。路径补全只对 ``path_commands`` 中的命令生效。
    """

    def __init__(
        self,
        commands: Sequence[tuple[str, str]],
        *,
        path_commands: frozenset[str] = frozenset({"/image"}),
    ) -> None:
        self._commands = tuple(commands)
        self._path_commands = path_commands
        self._path_completer = PathCompleter(expanduser=True, min_input_len=1)

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/") or "\n" in text:
            return

        command, separator, argument = text.partition(" ")
        if not separator:
            for name, description in self._commands:
                if name.startswith(text):
                    yield Completion(
                        name,
                        start_position=-len(text),
                        display_meta=description,
                    )
            return

        if command not in self._path_commands:
            return
        # 去掉命令和路径之间的多余空格，保持补全位置与原缓冲区尾部对齐。
        trimmed = argument.lstrip()
        yield from self._path_completer.get_completions(
            Document(trimmed, cursor_position=len(trimmed)), complete_event
        )


@dataclass(slots=True)
class _CommandMenuState:
    """在不改写输入缓冲区文本的前提下跟踪菜单当前高亮项与滚动窗口。"""

    selected_index: int = 0
    offset: int = 0
    _last_key: tuple[str, tuple[str, ...]] = ("", ())

    def sync(self, buffer: Buffer) -> list[Completion]:
        state = buffer.complete_state
        if state is None or not state.completions:
            self.selected_index = 0
            self.offset = 0
            self._last_key = ("", ())
            return []

        completions = state.completions
        key = (buffer.document.text_before_cursor, tuple(item.text for item in completions))
        if key != self._last_key:
            self.selected_index = 0
            self.offset = 0
            self._last_key = key
        else:
            self.selected_index = max(0, min(self.selected_index, len(completions) - 1))
        return completions

    def move(self, buffer: Buffer, delta: int) -> None:
        completions = self.sync(buffer)
        if not completions:
            return
        self.selected_index = (self.selected_index + delta) % len(completions)

    def selected(self, buffer: Buffer) -> Completion | None:
        completions = self.sync(buffer)
        if not completions:
            return None
        return completions[self.selected_index]


def _render_menu_fragments(buffer: Buffer, state: _CommandMenuState) -> StyleAndTextTuples:
    """用 ``FormattedTextControl`` 绘制轻量无边框的命令行菜单。"""
    completions = state.sync(buffer)
    if not completions:
        return []

    if state.selected_index < state.offset:
        state.offset = state.selected_index
    elif state.selected_index >= state.offset + MAX_VISIBLE_COMMANDS:
        state.offset = state.selected_index - MAX_VISIBLE_COMMANDS + 1
    max_offset = max(0, len(completions) - MAX_VISIBLE_COMMANDS)
    state.offset = max(0, min(state.offset, max_offset))

    visible = completions[state.offset : state.offset + MAX_VISIBLE_COMMANDS]
    label_width = max(get_cwidth(item.display_text) for item in visible)

    fragments: StyleAndTextTuples = []
    for idx, item in enumerate(visible, start=state.offset):
        if fragments:
            fragments.append(("", "\n"))
        is_current = idx == state.selected_index
        if is_current:
            fragments.append(("class:command-menu.pointer", "❯ "))
            cmd_style = "class:command-menu.command.current"
            desc_style = "class:command-menu.description.current"
        else:
            fragments.append(("", "  "))
            cmd_style = "class:command-menu.command"
            desc_style = "class:command-menu.description"

        fragments.append((cmd_style, item.display_text))
        meta = item.display_meta_text
        if meta:
            padding = " " * max(2, label_width - get_cwidth(item.display_text) + 3)
            fragments.append(("", padding))
            fragments.append((desc_style, meta))

    if len(completions) > MAX_VISIBLE_COMMANDS:
        hint = f"\n  ↑/↓ 共 {len(completions)} 项（{state.selected_index + 1}/{len(completions)}）"
        fragments.append(("class:command-menu.hint", hint))
    return fragments


def _build_menu_key_bindings(
    buffer: Buffer,
    state: _CommandMenuState,
    *,
    path_commands: frozenset[str],
) -> KeyBindings:
    """构造与自定义命令菜单联动的按键行为。"""
    bindings = KeyBindings()
    has_menu = Condition(lambda: bool(state.sync(buffer))) & has_focus(buffer)

    @bindings.add("down", filter=has_menu)
    @bindings.add("c-n", filter=has_menu)
    def _next(event: KeyPressEvent) -> None:
        state.move(buffer, 1)

    @bindings.add("up", filter=has_menu)
    @bindings.add("c-p", filter=has_menu)
    def _prev(event: KeyPressEvent) -> None:
        state.move(buffer, -1)

    @bindings.add("escape", filter=has_menu)
    def _dismiss(event: KeyPressEvent) -> None:
        buffer.cancel_completion()

    @bindings.add("tab", filter=has_menu)
    def _tab_complete(event: KeyPressEvent) -> None:
        selected = state.selected(buffer)
        if selected is None:
            return
        completing_command = " " not in buffer.document.text_before_cursor
        buffer.apply_completion(selected)
        if completing_command and selected.text in path_commands:
            buffer.insert_text(" ")

    @bindings.add("escape", "c-j", eager=True)
    def _insert_newline(event: KeyPressEvent) -> None:
        buffer.cancel_completion()
        buffer.newline(copy_margin=False)

    @bindings.add("enter")
    def _accept_or_submit(event: KeyPressEvent) -> None:
        selected = state.selected(buffer)
        if selected is not None:
            before = buffer.document.text_before_cursor
            completing_command = " " not in before
            if completing_command and selected.text in path_commands and before != selected.text:
                buffer.apply_completion(selected)
                buffer.insert_text(" ")
                return
            buffer.apply_completion(selected)
            if not completing_command and selected.text.endswith(("/", "\\")):
                return
        buffer.validate_and_handle()

    return bindings


def _newline_keypresses() -> list[KeyPress]:
    """用 ``(Escape, ControlJ)`` 作为内部换行键序列，避免与普通 Enter 冲突。"""
    return [KeyPress(Keys.Escape, ""), KeyPress(Keys.ControlJ, "\n")]


def _decode_csi_u(sequence: str) -> list[KeyPress] | None:
    """解析 Kitty / CSI u 按键序列，识别 Shift+Enter 并兼容启用标志后的基础按键。"""
    if not (sequence.startswith("\x1b[") and sequence.endswith("u")):
        return None
    body = sequence[2:-1]
    if not body:
        return None

    parts = body.split(";")
    if len(parts) > 2:
        return None

    code_text = parts[0].split(":")[0]
    if not code_text.isdigit():
        return None
    codepoint = int(code_text)

    modifier = 1
    event_type = 1
    if len(parts) == 2:
        mod_parts = parts[1].split(":")
        if not mod_parts[0].isdigit():
            return None
        modifier = int(mod_parts[0])
        if len(mod_parts) > 1:
            if not mod_parts[1].isdigit():
                return None
            event_type = int(mod_parts[1])

    # Kitty 协议 event_type == 3 表示松开按键，直接忽略避免重复触发。
    if event_type == 3:
        return []

    mod_mask = max(0, modifier - 1)
    shift = bool(mod_mask & 1)
    alt = bool(mod_mask & 2)
    ctrl = bool(mod_mask & 4)

    if codepoint == 13 and (shift or ctrl) and not alt:
        return _newline_keypresses()
    if codepoint == 13:
        enter_key = KeyPress(Keys.ControlM, "\r")
        return [KeyPress(Keys.Escape, "\x1b"), enter_key] if alt else [enter_key]

    if codepoint == 27 and mod_mask == 0:
        return [KeyPress(Keys.Escape, "\x1b")]

    if codepoint == 9:
        if shift and not ctrl and not alt:
            return [KeyPress(Keys.BackTab, "\x1b[Z")]
        return [KeyPress(Keys.Tab, "\t")]

    if codepoint in (8, 127):
        backspace_key = KeyPress(Keys.Backspace, "\x7f")
        return [KeyPress(Keys.Escape, "\x1b"), backspace_key] if (alt or ctrl) else [backspace_key]

    if codepoint == 32:
        if ctrl and not alt:
            return [KeyPress(Keys.ControlSpace, " ")]
        space = KeyPress(" ", " ")
        return [KeyPress(Keys.Escape, "\x1b"), space] if alt else [space]

    if ctrl and 97 <= codepoint <= 122:
        ctrl_key = _CTRL_LETTER_KEYS[chr(codepoint)]
        kp = KeyPress(ctrl_key, chr(codepoint - 96))
        return [KeyPress(Keys.Escape, "\x1b"), kp] if alt else [kp]

    if alt and not ctrl and 32 <= codepoint <= 126:
        ch = chr(codepoint)
        return [KeyPress(Keys.Escape, "\x1b"), KeyPress(ch, ch)]

    return None


def _is_win32_shift_enter(event_record: Any) -> bool:
    return bool(
        getattr(event_record, "KeyDown", False)
        and getattr(event_record, "VirtualKeyCode", 0) == _VK_RETURN
        and (getattr(event_record, "ControlKeyState", 0) & _WIN32_SHIFT_PRESSED)
        and not (getattr(event_record, "ControlKeyState", 0) & _WIN32_CTRL_OR_ALT_MASK)
    )


def _supports_vt_output(output: Output | None) -> bool:
    return output is not None and (
        isinstance(output, Vt100_Output) or hasattr(output, "vt100_output")
    )


class _ShiftEnterInput(Input):
    """在单次输入会话中识别跨终端的 ``Shift+Enter``（CSI u / modifyOtherKeys / Win32）。"""

    def __init__(self, inner: Input, *, output: Output | None = None) -> None:
        self._inner = inner
        self._output = output
        self._pending: list[KeyPress] = []

    def fileno(self) -> int:
        return self._inner.fileno()

    def typeahead_hash(self) -> str:
        return self._inner.typeahead_hash()

    @property
    def closed(self) -> bool:
        return self._inner.closed

    def flush(self) -> None:
        self._inner.flush()

    def close(self) -> None:
        self._inner.close()

    def cooked_mode(self) -> AbstractContextManager[None]:
        return self._inner.cooked_mode()

    def attach(self, input_ready_callback: Callable[[], None]) -> AbstractContextManager[None]:
        return self._inner.attach(input_ready_callback)

    def detach(self) -> AbstractContextManager[None]:
        return self._inner.detach()

    @contextmanager
    def _vt_keyboard_protocol(self) -> Iterator[None]:
        if not _supports_vt_output(self._output):
            yield
            return
        assert self._output is not None
        # 开启 xterm modifyOtherKeys=1 与 Kitty flag=1，让支持的终端区分 Shift+Enter。
        self._output.write_raw("\x1b[>4;1m\x1b[>1u")
        self._output.flush()
        try:
            yield
        finally:
            self._output.write_raw("\x1b[<u\x1b[>4m")
            self._output.flush()

    @contextmanager
    def _win32_shift_enter_hook(self) -> Iterator[None]:
        if sys.platform != "win32":
            yield
            return
        reader = getattr(self._inner, "console_input_reader", None)
        if reader is None:
            yield
            return

        if hasattr(reader, "_get_keys"):
            orig_get_keys = reader._get_keys

            def patched_get_keys(read: Any, input_records: Any) -> Iterator[str]:
                from prompt_toolkit.win32_types import KEY_EVENT_RECORD, EventTypes

                for index in range(read.value):
                    record = input_records[index]
                    if record.EventType not in EventTypes:
                        continue
                    event_record = getattr(record.Event, EventTypes[record.EventType])
                    if _is_win32_shift_enter(event_record):
                        yield "\x1b[13;2u"
                    elif isinstance(event_record, KEY_EVENT_RECORD) and event_record.KeyDown:
                        u_char = event_record.uChar.UnicodeChar
                        if u_char != "\x00":
                            yield u_char

            reader._get_keys = patched_get_keys
            try:
                yield
            finally:
                reader._get_keys = orig_get_keys
            return

        if hasattr(reader, "_event_to_key_presses"):
            orig_convert = reader._event_to_key_presses

            def patched_convert(event_record: Any) -> list[KeyPress]:
                if _is_win32_shift_enter(event_record):
                    return _newline_keypresses()
                return list(orig_convert(event_record))

            reader._event_to_key_presses = patched_convert
            try:
                yield
            finally:
                reader._event_to_key_presses = orig_convert
            return

        yield

    @contextmanager
    def raw_mode(self) -> Iterator[None]:
        with (
            self._inner.raw_mode(),
            self._win32_shift_enter_hook(),
            self._vt_keyboard_protocol(),
        ):
            yield

    def _transform_keys(self, keys: list[KeyPress], *, allow_pending: bool) -> list[KeyPress]:
        combined = [*self._pending, *keys]
        self._pending.clear()
        out: list[KeyPress] = []
        index = 0
        total = len(combined)

        while index < total:
            current = combined[index]
            if (
                current.key == Keys.Escape
                and current.data == "\x1b"
                and index + 1 < total
                and combined[index + 1].data == "["
            ):
                cursor = index + 2
                while (
                    cursor < total
                    and len(combined[cursor].data) == 1
                    and combined[cursor].data in _CSI_U_CHARS
                ):
                    cursor += 1
                if cursor == total and allow_pending:
                    self._pending.extend(combined[index:])
                    break
                if cursor < total and combined[cursor].data == "u":
                    seq = "".join(item.data for item in combined[index : cursor + 1])
                    mapped = _decode_csi_u(seq)
                    if mapped is not None:
                        out.extend(mapped)
                        index = cursor + 1
                        continue

            if current.key == Keys.ControlM and current.data in _MODIFY_OTHER_KEYS_NEWLINE:
                out.extend(_newline_keypresses())
            else:
                out.append(current)
            index += 1

        return out

    def read_keys(self) -> list[KeyPress]:
        return self._transform_keys(self._inner.read_keys(), allow_pending=True)

    def flush_keys(self) -> list[KeyPress]:
        return self._transform_keys(self._inner.flush_keys(), allow_pending=False)


def attach_command_menu(
    session: PromptSession[Any],
    *,
    path_commands: frozenset[str] = frozenset({"/image"}),
) -> None:
    """将原生补全浮层替换为输入行上方的自定义轻量命令菜单，并启用 Shift+Enter 换行。"""
    if not isinstance(session.app.input, _ShiftEnterInput):
        session.app.input = _ShiftEnterInput(session.app.input, output=session.app.output)
    session.app.ttimeoutlen = 0.05

    buffer = session.default_buffer
    state = _CommandMenuState()

    def _on_completions_changed(_buf: Buffer) -> None:
        state.sync(buffer)

    buffer.on_completions_changed += _on_completions_changed

    menu_filter = Condition(lambda: bool(state.sync(buffer))) & has_focus(buffer) & ~is_done
    menu_panel = ConditionalContainer(
        HSplit(
            [
                Window(height=1, char="─", style="class:command-menu.border"),
                Window(
                    content=FormattedTextControl(lambda: _render_menu_fragments(buffer, state)),
                    dont_extend_height=True,
                    wrap_lines=False,
                ),
                Window(height=1, char="─", style="class:command-menu.border"),
            ]
        ),
        filter=menu_filter,
    )

    for container in walk(session.layout.container):
        if not isinstance(container, FloatContainer):
            continue
        body = container.content
        if not isinstance(body, HSplit):
            continue
        removed_menu = False
        kept_floats = []
        for floating in container.floats:
            if isinstance(floating.content, (CompletionsMenu, MultiColumnCompletionsMenu)):
                removed_menu = True
                continue
            kept_floats.append(floating)
        if not removed_menu:
            continue
        container.floats[:] = kept_floats
        body.children.insert(0, menu_panel)
        session.reserve_space_for_menu = 0
        break

    menu_bindings = _build_menu_key_bindings(buffer, state, path_commands=path_commands)
    if session.key_bindings is None:
        session.key_bindings = menu_bindings
    else:
        session.key_bindings = merge_key_bindings([session.key_bindings, menu_bindings])


__all__ = [
    "MAX_VISIBLE_COMMANDS",
    "PROMPT_STYLE",
    "SlashCommandCompleter",
    "attach_command_menu",
]
