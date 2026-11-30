"""prompt_toolkit 行内可搜索历史会话选择器（透明底、青色高亮、原地展开）。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from doudou.gateway.history import ThreadInfo, format_thread_time
from doudou.utils.text import truncate

#: 最多同时显示多少条会话（超出后随光标滚动窗口）。
MAX_VISIBLE_THREADS = 8

#: 透明底适配任意终端主题，用青色指针/选中行与绿色当前标记呼应 CLI 整体配色。
THREAD_PICKER_STYLE = Style.from_dict(
    {
        "picker.border": "fg:ansibrightblack",
        "picker.title": "bold",
        "picker.prompt": "ansicyan bold",
        "picker.pointer": "ansicyan bold",
        "picker.current": "ansigreen bold",
        "picker.preview": "",
        "picker.preview.current": "ansicyan bold",
        "picker.meta": "ansibrightblack",
        "picker.hint": "ansibrightblack",
        "picker.empty": "ansibrightblack italic",
    }
)


@dataclass(slots=True)
class _ThreadPickerState:
    """维护搜索过滤结果、选中索引与可视滚动偏移。"""

    threads: tuple[ThreadInfo, ...]
    timezone_name: str
    current: str | None = None
    filtered: list[ThreadInfo] = field(default_factory=list)
    selected_index: int = 0
    offset: int = 0

    def __post_init__(self) -> None:
        self.filtered = list(self.threads)
        if self.current:
            for idx, item in enumerate(self.filtered):
                if item.thread_id == self.current:
                    self.selected_index = idx
                    break

    def selected_thread(self) -> ThreadInfo | None:
        if not self.filtered:
            return None
        return self.filtered[self.selected_index]

    def move(self, delta: int) -> None:
        if not self.filtered:
            return
        self.selected_index = (self.selected_index + delta) % len(self.filtered)

    def apply_filter(self, query: str) -> None:
        previous = self.selected_thread()
        previous_id = previous.thread_id if previous is not None else None
        terms = query.strip().lower().split()
        if not terms:
            self.filtered = list(self.threads)
        else:
            self.filtered = [
                item
                for item in self.threads
                if _matches_terms(item, terms, timezone_name=self.timezone_name)
            ]

        if not self.filtered:
            self.selected_index = 0
            self.offset = 0
            return

        if previous_id is not None:
            for idx, item in enumerate(self.filtered):
                if item.thread_id == previous_id:
                    self.selected_index = idx
                    return
        self.selected_index = 0
        self.offset = 0


def _matches_terms(item: ThreadInfo, terms: Sequence[str], *, timezone_name: str) -> bool:
    haystack = " ".join(
        (
            item.thread_id,
            item.preview,
            item.channel or "",
            item.conversation_id or "",
            format_thread_time(item.updated_at, timezone_name),
        )
    ).lower()
    return all(term in haystack for term in terms)


def _display_title(item: ThreadInfo) -> str:
    return item.preview or item.conversation_id or "（暂无对话内容）"


def _render_rows(state: _ThreadPickerState) -> StyleAndTextTuples:
    if not state.filtered:
        return [("class:picker.empty", "  没有匹配的历史会话")]

    if state.selected_index < state.offset:
        state.offset = state.selected_index
    elif state.selected_index >= state.offset + MAX_VISIBLE_THREADS:
        state.offset = state.selected_index - MAX_VISIBLE_THREADS + 1
    max_offset = max(0, len(state.filtered) - MAX_VISIBLE_THREADS)
    state.offset = max(0, min(state.offset, max_offset))

    visible = state.filtered[state.offset : state.offset + MAX_VISIBLE_THREADS]
    # 按可见项计算统一摘要列宽，避免过长 ID 或中英文混排把元数据推得参差不齐。
    titles = [truncate(_display_title(item), 34) for item in visible]
    title_width = max(get_cwidth(title) for title in titles)

    fragments: StyleAndTextTuples = []
    for offset_idx, (item, title) in enumerate(zip(visible, titles, strict=True)):
        if fragments:
            fragments.append(("", "\n"))
        idx = state.offset + offset_idx
        is_selected = idx == state.selected_index
        is_active = bool(state.current and item.thread_id == state.current)

        if is_selected:
            fragments.append(("class:picker.pointer", "❯ "))
        else:
            fragments.append(("", "  "))

        if is_active:
            fragments.append(("class:picker.current", "[当前] "))
        else:
            fragments.append(("", "       "))

        title_style = (
            "class:picker.preview.current"
            if is_selected
            else ("class:picker.preview" if item.preview else "class:picker.meta")
        )
        fragments.append((title_style, title))

        padding = " " * max(2, title_width - get_cwidth(title) + 3)
        short_id = truncate(item.thread_id, 26)
        meta = (
            f"{short_id} · {item.channel or '—'} · "
            f"{item.message_count} 条 · {format_thread_time(item.updated_at, state.timezone_name)}"
        )
        fragments.append(("class:picker.meta", f"{padding}{meta}"))

    return fragments


def _build_picker(
    threads: Sequence[ThreadInfo],
    *,
    current: str | None = None,
    timezone_name: str = "UTC",
) -> Application[str | None]:
    """构造行内可搜索历史会话选择器，原地展开并在结束后擦除。"""
    state = _ThreadPickerState(
        threads=tuple(threads),
        timezone_name=timezone_name,
        current=current,
    )
    search_buffer = Buffer(
        multiline=False,
        on_text_changed=lambda buf: state.apply_filter(buf.text),
    )

    search_window = Window(
        content=BufferControl(
            buffer=search_buffer,
            input_processors=[BeforeInput([("class:picker.prompt", "搜索 › ")])],
        ),
        height=1,
    )

    def _header() -> StyleAndTextTuples:
        return [
            ("class:picker.title", "历史会话 "),
            ("class:picker.meta", f"（{len(state.filtered)}/{len(state.threads)}）"),
        ]

    def _footer() -> StyleAndTextTuples:
        count = len(state.filtered)
        prefix = (
            f"第 {state.selected_index + 1}/{count} 条 · " if count > MAX_VISIBLE_THREADS else ""
        )
        return [("class:picker.hint", f"{prefix}↑/↓ 选择 · Enter 继续 · Esc / Ctrl+C 取消")]

    container = HSplit(
        [
            Window(content=FormattedTextControl(_header), height=1),
            search_window,
            Window(height=1, char="─", style="class:picker.border"),
            Window(
                content=FormattedTextControl(lambda: _render_rows(state)),
                dont_extend_height=True,
                wrap_lines=False,
            ),
            Window(height=1, char="─", style="class:picker.border"),
            Window(content=FormattedTextControl(_footer), height=1),
        ]
    )

    bindings = KeyBindings()

    @bindings.add("down")
    @bindings.add("c-n")
    def _next(event: KeyPressEvent) -> None:
        state.move(1)

    @bindings.add("up")
    @bindings.add("c-p")
    def _prev(event: KeyPressEvent) -> None:
        state.move(-1)

    def _finish(event: KeyPressEvent, value: str | None) -> None:
        # KeyProcessor 在未匹配连击回溯（如 Esc 后紧跟 Ctrl+C）时不会重新检查 app.is_done，
        # 同一批次按键可能连续触发退出绑定；先判重避免抛出 Return value already set。
        if not event.app.is_done:
            event.app.exit(result=value)

    @bindings.add("enter")
    def _confirm(event: KeyPressEvent) -> None:
        selected = state.selected_thread()
        if selected is not None:
            _finish(event, selected.thread_id)

    @bindings.add("escape")
    @bindings.add("c-c", eager=True)
    def _cancel(event: KeyPressEvent) -> None:
        _finish(event, None)

    app: Application[str | None] = Application(
        layout=Layout(container, focused_element=search_window),
        key_bindings=bindings,
        style=THREAD_PICKER_STYLE,
        mouse_support=False,
        full_screen=False,
        erase_when_done=True,
    )
    # 缩短 ESC 前缀等待窗口，避免用户按 Esc 未立刻反应而紧接着按 Ctrl+C；
    # 50ms 仍足以接收终端发出的方向键序列。
    app.ttimeoutlen = 0.05
    return app


def select_thread_picker(
    threads: Sequence[ThreadInfo],
    *,
    current: str | None = None,
    timezone_name: str = "UTC",
) -> str | None:
    """在终端原地展开历史会话选择器，返回选中的 ``thread_id``；取消返回 ``None``。"""
    if not threads:
        return None
    return _build_picker(threads, current=current, timezone_name=timezone_name).run()


__all__ = ["MAX_VISIBLE_THREADS", "THREAD_PICKER_STYLE", "select_thread_picker"]
