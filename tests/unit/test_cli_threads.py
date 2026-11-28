"""CLI 历史会话悬浮选择框测试。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from doudou.channels.cli_threads import _build_dialog, select_thread_dialog


class _FakeApplication:
    def __init__(self, result: str | None) -> None:
        self._result = result

    def run(self) -> str | None:
        return self._result


def test_select_thread_dialog_passes_options_and_returns_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_build(options: Sequence[tuple[str, str]], *, current: str | None) -> _FakeApplication:
        captured["options"] = list(options)
        captured["current"] = current
        return _FakeApplication("t1")

    monkeypatch.setattr("doudou.channels.cli_threads._build_dialog", fake_build)

    result = select_thread_dialog([("t1", "one"), ("t2", "two")], current="t2")

    assert result == "t1"
    assert captured["options"] == [("t1", "one"), ("t2", "two")]
    assert captured["current"] == "t2"


def test_select_thread_dialog_returns_none_when_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "doudou.channels.cli_threads._build_dialog",
        lambda _options, *, current: _FakeApplication(None),
    )

    assert select_thread_dialog([("t1", "one")], current=None) is None


def test_thread_dialog_confirm_and_cancel() -> None:
    """Enter 直接确认当前项，Esc 返回取消。"""
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_dialog([("t1", "one"), ("t2", "two")], current="t2")
            assert app.run(pre_run=lambda: pipe.send_text("\r")) == "t2"

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = _build_dialog([("t1", "one")], current=None)
            assert app.run(pre_run=lambda: pipe.send_text("\x1b")) is None
