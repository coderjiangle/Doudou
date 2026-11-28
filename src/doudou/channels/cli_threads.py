"""prompt_toolkit 悬浮框：在交互式 REPL 里选择历史会话。"""

from __future__ import annotations

from collections.abc import Sequence

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent, merge_key_bindings
from prompt_toolkit.key_binding.defaults import load_key_bindings
from prompt_toolkit.layout import HSplit, Layout
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Button, Dialog, Label, RadioList

#: 历史会话选择框：黑底、白字、灰色边框，选中项深灰。
THREAD_DIALOG_STYLE = Style.from_dict(
    {
        "dialog": "bg:#000000 #ffffff",
        "dialog.body": "bg:#000000 #ffffff",
        "dialog frame.label": "#ffffff bg:#000000 bold",
        "frame.border": "fg:#888888 bg:#000000",
        "radio-list": "bg:#000000 #ffffff",
        "radio": "bg:#000000 #ffffff",
        "radio-selected": "bg:#333333 #ffffff bold",
        "radio-checked": "bg:#000000 #ffffff bold",
        "button": "bg:#000000 #ffffff",
        "button.focused": "bg:#333333 #ffffff bold",
        "button.arrow": "#ffffff bg:#000000",
        "button.text": "#ffffff bg:#000000",
        "shadow": "bg:#000000",
        "dialog shadow": "bg:#000000",
        "dialog.body shadow": "bg:#000000",
        "dialog.body scrollbar.background": "bg:#000000",
        "dialog.body scrollbar.button": "bg:#555555",
        "dialog.body scrollbar.arrow": "#ffffff bg:#000000",
    }
)


class _ThreadRadioList(RadioList[str]):
    """按 Enter 直接确认；同时保留鼠标点击即选中的行为。"""

    def _handle_enter(self) -> None:
        super()._handle_enter()
        get_app().exit(result=self.current_value)


def _build_dialog(
    options: Sequence[tuple[str, str]], *, current: str | None
) -> Application[str | None]:
    """构造居中的模态对话框；``options`` 为 ``(thread_id, 展示文本)``。"""
    default = current if any(thread_id == current for thread_id, _ in options) else None
    radio_list = _ThreadRadioList(values=list(options), default=default)

    def finish(value: str | None) -> None:
        get_app().exit(result=value)

    dialog = Dialog(
        title="历史会话",
        body=HSplit(
            [
                Label(text="方向键选择，Enter 继续，Esc 取消"),
                radio_list,
            ],
            padding=1,
        ),
        buttons=[
            Button(text="继续对话", handler=lambda: finish(radio_list.current_value)),
            Button(text="取消", handler=lambda: finish(None)),
        ],
        with_background=True,
    )

    bindings = KeyBindings()

    @bindings.add("escape")
    def _cancel(event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    return Application(
        layout=Layout(dialog),
        key_bindings=merge_key_bindings([load_key_bindings(), bindings]),
        style=THREAD_DIALOG_STYLE,
        mouse_support=True,
        full_screen=True,
    )


def select_thread_dialog(
    options: Sequence[tuple[str, str]],
    *,
    current: str | None = None,
) -> str | None:
    """弹出悬浮选择框，返回选中的 ``thread_id``；取消时返回 ``None``。"""
    if not options:
        return None
    return _build_dialog(options, current=current).run()


__all__ = ["select_thread_dialog"]
