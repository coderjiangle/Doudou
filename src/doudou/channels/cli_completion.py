"""prompt_toolkit completers for the interactive CLI channel."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, PathCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    FloatContainer,
    HSplit,
    VSplit,
    Window,
)
from prompt_toolkit.layout.layout import walk
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Frame

#: 补全菜单：黑底、白字、选中项深灰，并由 :func:`add_completion_border` 套一层边框。
PROMPT_STYLE = Style.from_dict(
    {
        "completion-menu": "bg:#000000 #ffffff",
        "completion-menu.completion": "bg:#000000 #d0d0d0",
        "completion-menu.completion.current": "bg:#333333 #ffffff bold",
        "completion-menu.meta.completion": "bg:#000000 #808080",
        "completion-menu.meta.completion.current": "bg:#333333 #ffffff",
        "scrollbar.background": "bg:#333333",
        "scrollbar.button": "bg:#888888",
        "frame": "bg:#000000",
        "frame.border": "fg:#888888 bg:#000000",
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
        yield from self._path_completer.get_completions(
            Document(argument, cursor_position=len(argument)), complete_event
        )


def build_key_bindings() -> KeyBindings:
    """REPL 的 Enter 行为：菜单有选中项时先接受补全，再提交。"""
    bindings = KeyBindings()

    @bindings.add("enter")
    def _accept_completion(event: KeyPressEvent) -> None:
        buffer = event.current_buffer
        state = buffer.complete_state
        if state is not None and state.current_completion is not None:
            buffer.apply_completion(state.current_completion)
        buffer.validate_and_handle()

    return bindings


def add_completion_border(session: PromptSession[Any]) -> None:
    """把补全菜单移到输入行上方，并套上 ``Frame`` 边框。

    prompt_toolkit 默认把补全菜单作为浮层放在光标下方；这里把它从浮层移到
    输入行的 HSplit 前面，菜单就会在输入行上方展开，同时仍然受原 Filter 控制。
    """
    for container in walk(session.layout.container):
        if not isinstance(container, FloatContainer):
            continue
        for floating in container.floats:
            menu = floating.content
            if not isinstance(menu, CompletionsMenu):
                continue
            body = container.content
            if not isinstance(body, HSplit):
                continue
            container.floats.remove(floating)
            body.children.insert(
                0,
                ConditionalContainer(
                    VSplit(
                        [
                            Frame(menu, style="class:completion-menu.frame"),
                            Window(),
                        ]
                    ),
                    filter=menu.filter,
                ),
            )
            # 菜单已经移到上方，不再需要为“下方浮层”预留输入行空间。
            session.reserve_space_for_menu = 0
            return


__all__ = [
    "PROMPT_STYLE",
    "SlashCommandCompleter",
    "add_completion_border",
    "build_key_bindings",
]
