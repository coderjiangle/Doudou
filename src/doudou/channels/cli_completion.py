"""prompt_toolkit 斜杠命令菜单与路径补全（无阻塞、透明底、自定义行内渲染）。"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, PathCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, has_focus, is_done
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent, merge_key_bindings
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    FloatContainer,
    HSplit,
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.layout import walk
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

#: 菜单最多同时显示多少行（超出后滚动提示，避免顶高输入区）。
MAX_VISIBLE_COMMANDS = 8

#: 透明底适配用户浅色/深色终端，用青色突出选中命令，与 ``你 ›`` 呼应。
PROMPT_STYLE = Style.from_dict(
    {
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
        if not text.startswith("/"):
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


def attach_command_menu(
    session: PromptSession[Any],
    *,
    path_commands: frozenset[str] = frozenset({"/image"}),
) -> None:
    """将原生补全浮层替换为输入行上方的自定义轻量命令菜单。"""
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
