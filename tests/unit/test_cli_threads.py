"""CLI 行内可搜索历史会话选择器测试。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from doudou.channels.cli_threads import _build_picker, select_thread_picker
from doudou.gateway.history import ThreadInfo


def _threads() -> list[ThreadInfo]:
    now = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)
    return [
        ThreadInfo(
            thread_id="t-alpha",
            channel="cli",
            conversation_id="local",
            updated_at=now,
            message_count=4,
            preview="帮我排查上下文压缩问题",
        ),
        ThreadInfo(
            thread_id="t-beta",
            channel="web",
            conversation_id="web-1",
            updated_at=now,
            message_count=2,
            preview="看下这张报错截图",
        ),
    ]


class _FakeApplication:
    def __init__(self, result: str | None) -> None:
        self._result = result

    def run(self) -> str | None:
        return self._result


def test_select_thread_picker_returns_none_on_empty() -> None:
    assert select_thread_picker([]) is None


def test_select_thread_picker_passes_threads_and_returns_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_build(
        threads: Sequence[ThreadInfo],
        *,
        current: str | None,
        timezone_name: str,
    ) -> _FakeApplication:
        captured["threads"] = list(threads)
        captured["current"] = current
        captured["timezone_name"] = timezone_name
        return _FakeApplication("t-alpha")

    monkeypatch.setattr("doudou.channels.cli_threads._build_picker", fake_build)
    items = _threads()

    result = select_thread_picker(items, current="t-beta", timezone_name="Asia/Shanghai")

    assert result == "t-alpha"
    assert captured["threads"] == items
    assert captured["current"] == "t-beta"
    assert captured["timezone_name"] == "Asia/Shanghai"


def test_thread_picker_confirm_move_filter_and_cancel() -> None:
    """支持 current 定位、方向键移动、关键字过滤、Esc 与 Ctrl+C 取消。"""
    items = _threads()

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_picker(items, current="t-beta")
            assert app.run(pre_run=lambda: pipe.send_text("\r")) == "t-beta"

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_picker(items, current="t-alpha")
            assert app.run(pre_run=lambda: pipe.send_text("\x1b[B\r")) == "t-beta"

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_picker(items, current="t-alpha")
            # 输入预览关键字过滤到第二条后回车直接选中
            assert app.run(pre_run=lambda: pipe.send_text("报错\r")) == "t-beta"

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_picker(items)
            assert app.run(pre_run=lambda: pipe.send_text("\x1b")) is None

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_picker(items)
            assert (
                app.run(pre_run=lambda: pipe.send_text("\x03"), set_exception_handler=False) is None
            )

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_picker(items)
            # Esc 后紧跟 Ctrl+C 或 Enter 属于同一轮连击回溯，不应二次调用 app.exit() 抛异常。
            assert (
                app.run(pre_run=lambda: pipe.send_text("\x1b\x03"), set_exception_handler=False)
                is None
            )

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_picker(items)
            assert (
                app.run(pre_run=lambda: pipe.send_text("\x1b\r"), set_exception_handler=False)
                is None
            )

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_picker(items)
            # 确认默认行编辑键位（Backspace）依然可用
            assert (
                app.run(
                    pre_run=lambda: pipe.send_text("报错x\x7f\r"),
                    set_exception_handler=False,
                )
                == "t-beta"
            )
