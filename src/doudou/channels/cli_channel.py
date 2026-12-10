"""Interactive terminal channel for local development."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from weakref import WeakKeyDictionary

from langchain_core.messages import BaseMessage
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.markup import escape
from rich.prompt import Confirm
from rich.status import Status
from rich.table import Table

from doudou.agent.events import RunEvent
from doudou.agent.messages import MAX_IMAGE_BYTES, MAX_IMAGES, ImageInput, message_preview
from doudou.agent.react import ApprovalHook, RunResult, ToolApprovalRequest
from doudou.channels.base import InboundMessage, OutboundMessage
from doudou.channels.push import PushEvent
from doudou.gateway.history import ThreadInfo, format_thread_time
from doudou.gateway.runner import RunnerLike
from doudou.gateway.schema import RunRequest
from doudou.observability.logging import get_logger
from doudou.utils.text import truncate

if TYPE_CHECKING:
    from prompt_toolkit import PromptSession

logger = get_logger(__name__)

DEFAULT_CONVERSATION = ""
MAX_TOOL_RESULT_CHARS = 300


@dataclass(frozen=True, slots=True)
class _CommandSpec:
    """REPL 斜杠命令的展示信息。"""

    name: str
    usage: str
    description: str


_COMMANDS: tuple[_CommandSpec, ...] = (
    _CommandSpec("/new", "/new", "开启新会话（换新的 thread，清空上下文）"),
    _CommandSpec("/threads", "/threads", "打开历史会话选择器，搜索并继续之前的对话"),
    _CommandSpec(
        "/image",
        "/image [路径]",
        f"附加本地图片到下一轮消息（最多 {MAX_IMAGES} 张）；"
        "不带路径时查看待发送图片，/image clear 清空",
    ),
    _CommandSpec("/tools", "/tools", "列出已装载的工具"),
    _CommandSpec("/reasoning", "/reasoning [on|off]", "开关思考展示；不带参数时切换"),
    _CommandSpec("/help", "/help", "显示本帮助"),
    _CommandSpec("/exit", "/exit", "退出"),
    _CommandSpec("/quit", "/quit", "退出（同 /exit）"),
)


class CliImageError(ValueError):
    """CLI 读取或校验本地图片失败。"""


@dataclass(slots=True)
class _PendingImage:
    """等待随下一条消息发送的本地图片。"""

    path: str
    image: ImageInput


@dataclass(slots=True)
class _RenderState:
    """渲染过程中的临时状态。"""

    text_started: bool = False
    reasoning_started: bool = False
    buffer: str = ""
    live: Live | None = None
    status: Status | None = None
    pending_tools: int = 0
    rendered_any: bool = False
    last_refresh: float = 0.0

    def reset(self) -> None:
        self.text_started = False
        self.reasoning_started = False
        self.buffer = ""
        self.live = None
        self.status = None
        self.pending_tools = 0
        self.rendered_any = False
        self.last_refresh = 0.0


#: 流式 ``Live`` 刷新的最小间隔（秒），兼顾跟手度与大代码块重绘开销。
_LIVE_REFRESH_INTERVAL = 0.04
#: 生成期间轮询 Esc 按键的间隔（秒），兼顾手感与极低 CPU 占用。
_ESCAPE_POLL_INTERVAL = 0.03
#: 判断独立 Esc 与 CSI/SS3 组合键前缀的时间窗（秒）。
_ESCAPE_SEQUENCE_GRACE = 0.025


class _EscapeSession(Protocol):
    """非阻塞终端 Esc 按键会话抽象（兼容 Windows 控制台、POSIX 终端与单测替身）。"""

    def activate(self) -> None: ...
    def deactivate(self) -> None: ...
    def poll_escape(self) -> bool: ...


class _CustomEscapeSession:
    """将测试或调用方注入的布尔轮询函数适配为 ``_EscapeSession``。"""

    def __init__(self, poller: Callable[[], bool]) -> None:
        self._poller = poller

    def activate(self) -> None:
        return None

    def deactivate(self) -> None:
        return None

    def poll_escape(self) -> bool:
        return bool(self._poller())


class _Win32EscapeSession:
    """Windows 控制台下的 Esc 按键检测（显式忽略非 Esc 键及转义前缀，不拦截 Ctrl+C）。"""

    def activate(self) -> None:
        return None

    def deactivate(self) -> None:
        return None

    def poll_escape(self) -> bool:
        import msvcrt

        while msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                if msvcrt.kbhit():
                    msvcrt.getwch()
                continue
            if ch != "\x1b":
                continue
            # 短暂确认是否紧随 `[`/`O` 转义尾字符，避免把方向键/焦点序列前缀误判为 Esc。
            time.sleep(_ESCAPE_SEQUENCE_GRACE)
            if msvcrt.kbhit():
                nxt = msvcrt.getwch()
                if nxt in ("[", "O"):
                    deadline = time.monotonic() + 0.015
                    while time.monotonic() < deadline and msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
            return True
        return False


class _PosixEscapeSession:
    """POSIX 终端下的 cbreak 模式 Esc 检测（保留 ISIG，确保 Ctrl+C 仍走进程 SIGINT）。"""

    def __init__(self, stream: Any) -> None:
        self._fd = int(stream.fileno())
        self._old_attrs: list[Any] | None = None

    def activate(self) -> None:
        if self._old_attrs is not None or sys.platform == "win32":
            return
        import termios

        try:
            old = termios.tcgetattr(self._fd)
            new = list(old)
            # 仅关闭 ECHO 与 ICANON（保留 ISIG 与 OPOST），保证 Ctrl+C 仍走 SIGINT 且不破坏换行。
            new[3] = int(new[3]) & ~(termios.ECHO | termios.ICANON)
            cc = list(new[6])
            cc[termios.VMIN] = 1
            cc[termios.VTIME] = 0
            new[6] = cc
            termios.tcsetattr(self._fd, termios.TCSADRAIN, new)
            self._old_attrs = old
        except (OSError, termios.error):
            self._old_attrs = None

    def deactivate(self) -> None:
        if self._old_attrs is None or sys.platform == "win32":
            return
        import termios

        try:
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old_attrs)
        except (OSError, termios.error):
            pass
        finally:
            self._old_attrs = None

    def poll_escape(self) -> bool:
        if self._old_attrs is None or sys.platform == "win32":
            return False
        import select

        while select.select([self._fd], [], [], 0)[0]:
            data = os.read(self._fd, 1)
            if not data:
                return False
            if data != b"\x1b":
                continue
            # 若紧随后续字节到达，属于方向键/焦点事件等 ANSI 序列，排空后继续，不视为独立 Esc。
            if select.select([self._fd], [], [], _ESCAPE_SEQUENCE_GRACE)[0]:
                for _ in range(64):
                    if not select.select([self._fd], [], [], 0.005)[0]:
                        break
                    if not os.read(self._fd, 1):
                        break
                continue
            return True
        return False


class _EscapeMonitor:
    """协调单轮运行期间的 Esc 监听器与交互式确认时的标准输入临时让权。"""

    def __init__(self, session: _EscapeSession) -> None:
        self._session = session
        self._pause_depth = 0
        self._active = False
        self._stopped = False

    def start(self) -> None:
        if self._stopped or self._active or self._pause_depth > 0:
            return
        self._session.activate()
        self._active = True

    def stop(self) -> None:
        self._stopped = True
        if self._active:
            self._session.deactivate()
            self._active = False

    def pause(self) -> None:
        self._pause_depth += 1
        if self._active:
            self._session.deactivate()
            self._active = False

    def resume(self) -> None:
        if self._pause_depth > 0:
            self._pause_depth -= 1
        if self._pause_depth == 0 and not self._stopped and not self._active:
            self._session.activate()
            self._active = True

    async def watch(self, target: asyncio.Task[Any], on_escape: Callable[[], None]) -> None:
        """非阻塞轮询 Esc；命中时先触发回调并取消目标任务，不拦截 Ctrl+C。"""
        self.start()
        try:
            while not target.done():
                if self._pause_depth == 0 and self._active and self._session.poll_escape():
                    logger.info("cli.escape_interrupt")
                    on_escape()
                    target.cancel()
                    return
                await asyncio.sleep(_ESCAPE_POLL_INTERVAL)
        finally:
            self.stop()


#: 记录各 ``Console`` 当前活动的 Esc 监听器，供 ``make_approval_hook`` 暂停让出 stdin。
_ACTIVE_ESCAPE_MONITORS: WeakKeyDictionary[Console, _EscapeMonitor] = WeakKeyDictionary()


@asynccontextmanager
async def _suspend_escape_monitor(console: Console) -> AsyncIterator[None]:
    """在 ``Confirm.ask`` 期间暂停 Esc 监听器并恢复终端行缓冲，避免争夺标准输入。"""
    monitor = _ACTIVE_ESCAPE_MONITORS.get(console)
    if monitor is None:
        yield
        return
    monitor.pause()
    try:
        yield
    finally:
        monitor.resume()


def _stream_is_tty(stream: Any) -> bool:
    if stream is None:
        return False
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except Exception:
        return False


def _can_monitor_terminal_escape(console: Console) -> bool:
    """仅当 ``console`` 与 ``sys.stdin`` 都绑定到真实交互终端时才启用按键监听。"""
    return console.is_terminal and _stream_is_tty(console.file) and _stream_is_tty(sys.stdin)


def _build_default_escape_session() -> _EscapeSession:
    if sys.platform == "win32":
        return _Win32EscapeSession()
    return _PosixEscapeSession(sys.stdin)


def _read_image_bytes(path: Path) -> tuple[Path, bytes]:
    """在工作线程里完成路径展开、体积预检与读取，减少线程切换开销。"""
    resolved = path.expanduser()
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise CliImageError(f"无法读取图片 {resolved}：{exc}") from exc
    if not size:
        raise CliImageError(f"图片为空：{resolved}")
    if size > MAX_IMAGE_BYTES:
        max_mib = MAX_IMAGE_BYTES // (1024 * 1024)
        raise CliImageError(f"单张图片不能超过 {max_mib} MiB：{resolved}")
    try:
        return resolved, resolved.read_bytes()
    except OSError as exc:
        raise CliImageError(f"无法读取图片 {resolved}：{exc}") from exc


async def load_image_file(path: Path) -> ImageInput:
    """读取本地图片并转成可随消息发送的 ``ImageInput``。

    终端只能接收文件路径，不能直接粘贴图片二进制；这里用 ``to_thread`` 读取，
    并复用 :class:`ImageInput` 的格式与大小校验，避免 CLI 与通道各写一套规则。
    """
    resolved, data = await asyncio.to_thread(_read_image_bytes, path)
    try:
        image = ImageInput.from_bytes(data)
    except ValueError as exc:
        raise CliImageError(f"图片不可用 {resolved}：{exc}") from exc
    logger.debug("cli.image_loaded", path=str(resolved), bytes=len(data))
    return image


async def load_image_files(paths: Sequence[Path]) -> tuple[ImageInput, ...]:
    """读取一组图片；超过单条消息上限时直接拒绝。"""
    if len(paths) > MAX_IMAGES:
        raise CliImageError(f"每条消息最多支持 {MAX_IMAGES} 张图片。")
    images = [await load_image_file(path) for path in paths]
    return tuple(images)


def _strip_path_quotes(value: str) -> str:
    """去掉终端拖拽路径时常见的成对引号，保留 Windows 反斜杠原样。"""
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


class CliChannel:
    """终端通道：读入用户输入，把 ReAct 事件渲染成人看的输出。

    它实现了 ``Channel`` 协议（与其他通道并列启停），
    同时直接被 ``doudou chat`` / ``doudou ask`` 使用。
    """

    name = "cli"

    def __init__(
        self,
        runner: RunnerLike,
        *,
        stream: bool = True,
        echo_text: bool = True,
        console: Console | None = None,
        show_tool_calls: bool = True,
        show_reasoning: bool = True,
        max_tool_result_chars: int = MAX_TOOL_RESULT_CHARS,
        render_markdown: bool = True,
        escape_poller: Callable[[], bool] | None = None,
    ) -> None:
        self.runner = runner
        self.stream = stream
        #: 是否把模型输出的增量正文渲染到 ``console``。
        #: ``False`` 时只聚合不渲染，由调用方决定怎么输出最终答复（``--quiet``）。
        self.echo_text = echo_text
        self.console = console or Console()
        self.show_tool_calls = show_tool_calls
        self.show_reasoning = show_reasoning
        self.max_tool_result_chars = max_tool_result_chars
        self.render_markdown = render_markdown
        self._escape_poller = escape_poller
        self._state = _RenderState()
        self._active_threads: dict[str, str] = {}
        self._pending_images: list[_PendingImage] = []
        self._prompt_session: PromptSession[str] | None = None
        self._prompt_toolkit_disabled = False
        self._busy = False
        self._deferred_pushes: list[PushEvent] = []

    # ---------------------------------------------------------------- Channel 协议

    async def start(self) -> None:
        """无外部资源需要建立。"""
        return None

    async def stop(self) -> None:
        """无外部资源需要释放。"""
        return None

    async def send(self, message: OutboundMessage) -> None:
        """非流式地输出一条消息。"""
        self.console.print(message.text, markup=False, highlight=False)

    # ---------------------------------------------------------------- 入口

    def select_thread(self, conversation_id: str, thread_id: str) -> None:
        """指定某个终端会话标识接下来要继续使用的 ``thread_id``。"""
        self._active_threads[conversation_id] = thread_id

    async def show_thread_preview(self, thread_id: str) -> None:
        """展示选定历史会话的最近几轮对话摘要。"""
        messages = await self.runner.history(thread_id)
        self.console.print(f"[green]已切换到会话[/green] [dim]{thread_id}[/dim]")
        print_thread_preview(self.console, messages)

    async def ask(
        self,
        text: str,
        *,
        conversation_id: str = DEFAULT_CONVERSATION,
        images: Sequence[ImageInput] = (),
    ) -> RunResult:
        """跑一轮对话并渲染结果。"""
        if len(images) > MAX_IMAGES:
            raise CliImageError(f"每条消息最多支持 {MAX_IMAGES} 张图片。")
        if images:
            logger.info(
                "cli.ask_with_images",
                conversation_id=conversation_id,
                images=len(images),
                text_chars=len(text),
            )
        request = RunRequest(
            text=text,
            conversation_id=conversation_id,
            channel=self.name,
            thread_id=self._active_threads.get(conversation_id),
            images=tuple(images),
            show_reasoning=self.stream and self.echo_text and self.show_reasoning,
        )
        captured_events: list[RunEvent] = []
        resolved_thread_ref: list[str] = []

        async def _run_turn() -> tuple[str, RunResult]:
            resolved = await self.runner.resolve_thread(request)
            resolved_thread_ref.append(resolved)
            self._state.reset()
            if self.stream:
                turn_result = await self._consume(
                    self.runner.astream(request, thread_id=resolved),
                    thread_id=resolved,
                    events_out=captured_events,
                )
            else:
                turn_result = await self.runner.ainvoke(request, thread_id=resolved)
            return resolved, turn_result

        monitor = self._create_escape_monitor()
        if monitor is None:
            thread_id, result = await _run_turn()
        else:
            interrupted_by_esc = False

            def _mark_esc() -> None:
                nonlocal interrupted_by_esc
                interrupted_by_esc = True

            run_task = asyncio.create_task(_run_turn())
            _ACTIVE_ESCAPE_MONITORS[self.console] = monitor
            watch_task = asyncio.create_task(monitor.watch(run_task, _mark_esc))
            try:
                thread_id, result = await run_task
            except asyncio.CancelledError:
                if not interrupted_by_esc:
                    raise
                resolved_id = next(
                    (ev.thread_id for ev in reversed(captured_events) if ev.thread_id),
                    resolved_thread_ref[0] if resolved_thread_ref else "",
                )
                if resolved_id:
                    self._active_threads[conversation_id] = resolved_id
                if self.echo_text:
                    self.console.print("[yellow]已按 Esc 中断本轮运行。[/yellow]")
                messages: list[BaseMessage] = []
                if resolved_id:
                    with suppress(Exception):
                        messages = await self.runner.history(resolved_id)
                return RunResult(
                    text="",
                    steps=0,
                    messages=messages,
                    usage={},
                    events=captured_events,
                    ok=False,
                    error="运行已中断（Esc）",
                )
            finally:
                if not watch_task.done():
                    watch_task.cancel()
                with suppress(asyncio.CancelledError):
                    await watch_task
                if _ACTIVE_ESCAPE_MONITORS.get(self.console) is monitor:
                    _ACTIVE_ESCAPE_MONITORS.pop(self.console, None)
                monitor.stop()

        resolved_id = next(
            (ev.thread_id for ev in reversed(result.events) if ev.thread_id),
            thread_id,
        )
        if resolved_id:
            self._active_threads[conversation_id] = resolved_id
        self._finish(result)
        return result

    def _create_escape_monitor(self) -> _EscapeMonitor | None:
        if self._escape_poller is not None:
            return _EscapeMonitor(_CustomEscapeSession(self._escape_poller))
        if _can_monitor_terminal_escape(self.console):
            return _EscapeMonitor(_build_default_escape_session())
        return None

    def _get_prompt_session(self) -> PromptSession[str]:
        """按需创建带命令补全的输入会话（只在交互式终端使用）。"""
        if self._prompt_session is None:
            from prompt_toolkit import PromptSession
            from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
            from prompt_toolkit.formatted_text import HTML
            from prompt_toolkit.history import InMemoryHistory

            from doudou.channels.cli_completion import (
                PROMPT_STYLE,
                SlashCommandCompleter,
                attach_command_menu,
            )

            self._prompt_session = PromptSession(
                message=HTML("<ansicyan><b>你 ›</b></ansicyan> "),
                prompt_continuation=lambda width, _line, wrap: (
                    " " * width if wrap else f"{' ' * max(0, width - 2)}· "
                ),
                completer=SlashCommandCompleter(
                    [(spec.name, spec.description) for spec in _COMMANDS]
                ),
                complete_while_typing=True,
                auto_suggest=AutoSuggestFromHistory(),
                history=InMemoryHistory(),
                style=PROMPT_STYLE,
            )
            attach_command_menu(self._prompt_session)
        return self._prompt_session

    def _prompt_toolkit_available(self) -> bool:
        """当前终端是否支持 prompt_toolkit 的交互组件。"""
        return not self._prompt_toolkit_disabled and sys.stdin.isatty() and sys.stdout.isatty()

    async def _read_line(self) -> str:
        """读取一行输入；交互式终端用 prompt_toolkit，其他场景回退到 Rich。"""
        if not self._prompt_toolkit_available():
            return await asyncio.to_thread(self.console.input, "[bold cyan]你 ›[/] ")
        try:
            session = self._get_prompt_session()
            prompt_async = getattr(session, "prompt_async", None)
            if callable(prompt_async):
                from prompt_toolkit.patch_stdout import patch_stdout

                with patch_stdout(raw=True):
                    return str(await prompt_async())
            return await asyncio.to_thread(session.prompt)
        except EOFError:
            raise
        except Exception as exc:
            # 少数终端（mintty、部分 IDE 终端）无法建立 Windows 控制台；
            # 补全只是增强体验，不能让它把整个对话打断。
            self._prompt_toolkit_disabled = True
            self._prompt_session = None
            logger.warning("cli.prompt_toolkit_failed", error=str(exc))
            return await asyncio.to_thread(self.console.input, "[bold cyan]你 ›[/] ")

    def _render_push_event(self, event: PushEvent) -> None:
        """将服务端主动推送（定时任务 / 自主通知）渲染到终端。"""
        if event.source == "scheduled" and event.title:
            label = f"定时任务 · {event.title}"
        else:
            label = event.title or "主动通知"
        self.console.print(f"\n[bold yellow]\\[{escape(label)}][/bold yellow]")
        body = event.text.strip()
        if self._should_render_markdown() and body:
            self.console.print("[bold magenta]豆豆 ›[/bold magenta]")
            self.console.print(Markdown(body))
        else:
            self.console.print("[bold magenta]豆豆 ›[/bold magenta] ", end="")
            self.console.print(body, markup=False, highlight=False)
        self.console.print()

    def _flush_deferred_pushes(self) -> None:
        while self._deferred_pushes:
            self._render_push_event(self._deferred_pushes.pop(0))

    async def _listen_push(self) -> None:
        subscribe = getattr(self.runner, "subscribe_push", None)
        if not callable(subscribe):
            return
        try:
            async for event in subscribe(self.name):
                if not isinstance(event, PushEvent):
                    continue
                if self._busy:
                    self._deferred_pushes.append(event)
                else:
                    self._render_push_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("cli.push_listener_stopped", error=str(exc))

    async def repl(self, *, conversation_id: str = DEFAULT_CONVERSATION) -> None:
        """交互式多轮对话循环（连向 serve 时自动监听主动推送）。"""
        self._print_banner()
        push_task: asyncio.Task[None] | None = None
        if callable(getattr(self.runner, "subscribe_push", None)):
            push_task = asyncio.create_task(self._listen_push())

        try:
            while True:
                self._flush_deferred_pushes()
                try:
                    raw = await self._read_line()
                except (EOFError, KeyboardInterrupt):
                    self.console.print()
                    break

                text = raw.strip()
                if text.startswith("/"):
                    self._busy = True
                    try:
                        keep_going = await self._handle_command(
                            text, conversation_id=conversation_id
                        )
                    finally:
                        self._busy = False
                    if not keep_going:
                        break
                    continue
                # 没有文字但已附加图片时允许直接回车发送纯图片消息。
                if not text and not self._pending_images:
                    continue

                images = tuple(item.image for item in self._pending_images)
                self._busy = True
                try:
                    result = await self.ask(text, conversation_id=conversation_id, images=images)
                    self._pending_images.clear()
                    if result.ok:
                        self.console.print(
                            f"[dim]（{result.steps} 步，{_usage_text(result.usage)}）[/dim]"
                        )
                    self.console.print()
                finally:
                    self._busy = False
                    self._flush_deferred_pushes()
        finally:
            if push_task is not None:
                push_task.cancel()
                with suppress(asyncio.CancelledError):
                    await push_task

        self.console.print("[dim]再见。[/dim]")

    # ---------------------------------------------------------------- 渲染

    async def deliver(self, message: InboundMessage, events: AsyncIterator[RunEvent]) -> None:
        """实现 ``EventSink``：把事件流渲染到终端。

        与 :meth:`ask` 的区别是它**不自己发起运行** —— 请求已经由
        ``gateway.MessageRouter`` 组装好，这里只负责消费与渲染。
        """
        request = RunRequest(
            text=message.text,
            conversation_id=message.session_key,
            channel=self.name,
            user_id=message.user_id,
            images=message.images,
        )
        thread_id = await self.runner.resolve_thread(request)
        self._state.reset()
        result = await self._consume(events, thread_id=thread_id)
        self._finish(result)

    async def _consume(
        self,
        stream: AsyncIterator[RunEvent],
        *,
        thread_id: str,
        events_out: list[RunEvent] | None = None,
    ) -> RunResult:
        """消费事件流：边渲染边聚合，返回与 ``ainvoke`` 等价的结果。"""
        events: list[RunEvent] = events_out if events_out is not None else []
        text = ""
        steps = 0
        usage: dict[str, int] = {}
        error: str | None = None
        cancelled = False

        self._start_thinking()
        try:
            async for event in stream:
                events.append(event)
                self._render(event)
                if event.type == "run_end":
                    text = event.text
                    steps = event.step
                    usage = event.usage
                elif event.type == "error":
                    error = event.text
                    steps = event.step
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                with suppress(asyncio.CancelledError):
                    await aclose()
            # 确保异常或中断退出时也会停掉 Status 与 Live，并在中断时刷出已流出的半截正文。
            self._stop_thinking()
            self._finish_reasoning()
            if cancelled and self._should_render_markdown():
                self._flush_markdown()
            else:
                self._stop_live()
                if cancelled and self._state.text_started:
                    self.console.print()
                    self._state.text_started = False

        return RunResult(
            text=text,
            steps=steps,
            messages=await self.runner.history(thread_id),
            usage=usage,
            events=events,
            ok=error is None,
            error=error,
        )

    def _should_render_markdown(self) -> bool:
        """仅在启用渲染、输出正文且处于交互式终端时启用 Markdown。"""
        return self.render_markdown and self.echo_text and self.console.is_terminal

    def _start_thinking(self, label: str = "豆豆正在思考…") -> None:
        """在交互终端等待模型响应期间展示轻量等待状态，收到任何实际输出前停掉。"""
        if not (self.echo_text and self.console.is_terminal):
            return
        if (
            self._state.live is not None
            or self._state.text_started
            or self._state.reasoning_started
            or self._state.buffer
        ):
            return
        if self._state.status is None:
            status = self.console.status(f"[dim]{label}[/dim]", spinner="dots")
            status.start()
            self._state.status = status
        else:
            self._state.status.update(f"[dim]{label}[/dim]")

    def _stop_thinking(self) -> None:
        if self._state.status is not None:
            try:
                self._state.status.stop()
            finally:
                self._state.status = None

    def _finish_reasoning(self) -> None:
        """收口思考段，避免后续正文、工具输出或中断提示接在同一行。"""
        if self._state.reasoning_started:
            self.console.print()
            self._state.reasoning_started = False

    def _stop_live(self) -> None:
        if self._state.live is not None:
            try:
                self._state.live.stop()
            finally:
                self._state.live = None
                self._state.last_refresh = 0.0

    def _flush_markdown(self) -> None:
        """停掉动态预览，把缓冲里剩余文本以 Markdown 固化打印。"""
        self._stop_live()
        remaining = self._state.buffer
        self._state.buffer = ""
        if remaining.strip():
            self.console.print(Markdown(remaining))
            self._state.rendered_any = True
        self._state.text_started = False

    def _stream_markdown_delta(self, delta: str) -> None:
        self._state.text_started = True
        self._state.buffer += delta

        committed, tail = _split_completed_blocks(self._state.buffer)
        if committed:
            self._stop_live()
            if committed.strip():
                self.console.print(Markdown(committed))
                self._state.rendered_any = True
            self._state.buffer = tail

        if not self._state.buffer.strip():
            return

        now = time.monotonic()
        if self._state.live is None:
            self._state.live = Live(
                Markdown(self._state.buffer),
                console=self.console,
                transient=True,
                vertical_overflow="visible",
                auto_refresh=False,
            )
            self._state.live.start()
            self._state.last_refresh = now
        elif now - self._state.last_refresh >= _LIVE_REFRESH_INTERVAL:
            self._state.live.update(Markdown(self._state.buffer), refresh=True)
            self._state.last_refresh = now

    def _render(self, event: RunEvent) -> None:
        if event.type == "reasoning_delta":
            if not self.echo_text or not self.show_reasoning or not event.text:
                return
            self._stop_thinking()
            if not self._state.reasoning_started:
                self._break_line()
                self.console.print("思考：", style="dim")
                self._state.reasoning_started = True
            self.console.print(event.text, end="", style="dim", markup=False, highlight=False)
            return

        if event.type == "text_delta":
            if not self.echo_text or not event.text:
                return
            self._stop_thinking()
            self._finish_reasoning()
            if self._should_render_markdown():
                self._stream_markdown_delta(event.text)
            else:
                self._state.text_started = True
                self.console.print(event.text, end="", markup=False, highlight=False)
            return

        if event.type == "tool_call":
            # 工具执行（含 Confirm.ask）前先收口等待提示与流式输出，避免穿插。
            self._state.pending_tools += 1
            self._stop_thinking()
            self._break_line()
            if self.show_tool_calls:
                args = _format_args(event.tool_args or {})
                self.console.print(f"[dim]· 调用工具 [b]{event.tool_name}[/b]{args}[/dim]")
            return

        if event.type == "tool_result":
            self._state.pending_tools = max(0, self._state.pending_tools - 1)
            if self.show_tool_calls:
                marker = "←" if event.tool_ok else "✗"
                body = truncate(event.result or "", self.max_tool_result_chars)
                style = "dim" if event.tool_ok else "bold red"
                self.console.print(f"[{style}]  {marker} {body}[/]")
            if self._state.pending_tools == 0:
                self._start_thinking("豆豆正在整理…")
            return

        if event.type == "error":
            self._stop_thinking()
            self._break_line()
            self.console.print(f"[bold red]✗ {event.text}[/]")
            return

        if event.type == "run_end":
            self._stop_thinking()
            self._finish_reasoning()
            # AgentRunner.astream 在 yield run_end 之后、退出前会在 finally 打
            # runner.run_finished 日志；必须先停掉 Live 并固化正文，避免 stderr
            # 日志打断 Live 光标回退导致正文重复渲染。
            if self._should_render_markdown():
                self._flush_markdown()
            elif self._state.text_started:
                self.console.print()
                self._state.text_started = False
                self._state.rendered_any = True

    def _finish(self, result: RunResult) -> None:
        if not self.echo_text:
            return
        self._finish_reasoning()
        if self._should_render_markdown():
            self._flush_markdown()
            if not self._state.rendered_any and result.text:
                self.console.print(Markdown(result.text))
            return
        if self._state.text_started:
            self.console.print()
        elif result.text and not self._state.rendered_any:
            # 非流式（或模型一次性返回）时补上正文。
            self.console.print(result.text, markup=False, highlight=False)

    def _break_line(self) -> None:
        """收口思考与正文，避免工具日志或确认提示与流式输出粘在一起。"""
        self._finish_reasoning()
        if self._should_render_markdown():
            if self._state.live is not None or self._state.buffer or self._state.text_started:
                self._flush_markdown()
            return
        if self._state.text_started:
            self.console.print()
            self._state.text_started = False
            self._state.rendered_any = True

    # ---------------------------------------------------------------- REPL 命令

    def _print_banner(self) -> None:
        self.console.print(
            f"[bold]{self.runner.settings.app.agent.name}[/bold] "
            f"[dim]· 模型 {self.runner.model_label} · {self.runner.tool_count} 个工具[/dim]"
        )
        self.console.print(
            "[dim]输入 / 弹出命令菜单，Shift+Enter 换行，生成中按 Esc 中断，/exit 退出。[/dim]\n"
        )

    def _show_help(self) -> None:
        self.console.print("[bold]可用命令[/bold]")
        table = Table(show_header=True, header_style="bold")
        table.add_column("命令", style="bold")
        table.add_column("说明", style="dim")
        for spec in _COMMANDS:
            table.add_row(escape(spec.usage), escape(spec.description))
        self.console.print(table)
        self.console.print(
            "[dim]直接输入内容即向助手提问（Shift+Enter 换行，生成中按 Esc 中断）；"
            "已附加图片时直接回车可只发送图片。[/dim]"
        )

    async def _handle_command(self, command: str, *, conversation_id: str) -> bool:
        """处理斜杠命令；返回 ``False`` 表示应退出 REPL。

        是异步的：``/new``、``/threads`` 与 ``/tools`` 需要异步调用运行器。
        """
        parts = command.split(maxsplit=1)
        name = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if name in {"/exit", "/quit"}:
            return False
        if name == "/help":
            self._show_help()
            return True
        if name == "/reasoning":
            mode = arg.lower()
            if mode not in {"", "on", "off"}:
                self.console.print("[yellow]用法：/reasoning [on|off]（不带参数切换）[/yellow]")
                return True
            self.show_reasoning = not self.show_reasoning if not mode else mode == "on"
            logger.info("cli.reasoning_display_changed", enabled=self.show_reasoning)
            status = "开启" if self.show_reasoning else "关闭"
            self.console.print(f"[dim]思考展示已{status}（当前 CLI，流式输出时生效）。[/dim]")
            return True
        if name == "/tools":
            await self._print_tools()
            return True
        if name == "/new":
            self._active_threads.pop(conversation_id, None)
            thread_id = await self.runner.start_new_thread(conversation_id, channel=self.name)
            if thread_id and not thread_id.startswith("（"):
                self._active_threads[conversation_id] = thread_id
            self.console.print(f"[green]已开启新会话[/green] [dim]{thread_id}[/dim]")
            return True
        if name == "/threads":
            await self._select_thread_command(conversation_id=conversation_id)
            return True
        if name == "/image":
            await self._handle_image_command(arg)
            return True

        self.console.print(f"[yellow]未知命令：{escape(name)}（/help 查看可用命令）[/yellow]")
        return True

    async def _handle_image_command(self, arg: str) -> None:
        """暂存本地图片，等用户下一条消息一起发送。"""
        if not arg:
            if not self._pending_images:
                self.console.print(
                    f"[dim]用法：/image <图片路径>（可多次附加，最多 {MAX_IMAGES} 张）；"
                    "/image clear 清空待发送图片。[/dim]"
                )
                return
            names = "、".join(item.path for item in self._pending_images)
            self.console.print(
                f"[dim]待发送图片（{len(self._pending_images)}/{MAX_IMAGES}）："
                f"{escape(names)}[/dim]"
            )
            return

        if arg.lower() in {"clear", "清空"}:
            self._pending_images.clear()
            self.console.print("[green]已清空待发送图片。[/green]")
            return

        if len(self._pending_images) >= MAX_IMAGES:
            self.console.print(f"[yellow]每条消息最多支持 {MAX_IMAGES} 张图片。[/yellow]")
            return

        path_text = _strip_path_quotes(arg)
        try:
            image = await load_image_file(Path(path_text))
        except CliImageError as exc:
            self.console.print(f"[bold red]✗ {escape(str(exc))}[/]")
            return
        self._pending_images.append(_PendingImage(path=path_text, image=image))
        self.console.print(
            f"[green]已附加图片[/green] [dim]{escape(path_text)}[/dim] "
            f"[dim]（{len(self._pending_images)}/{MAX_IMAGES}，下一条消息发送）[/dim]"
        )

    async def _select_thread_command(self, *, conversation_id: str) -> None:
        threads = await self.runner.list_threads(limit=20)
        if not threads:
            self.console.print("[dim]暂无历史会话。[/dim]")
            return
        if not self._prompt_toolkit_available():
            self.console.print(
                "[yellow]当前终端不支持交互式会话选择器；请改用 doudou threads --list。[/yellow]"
            )
            return

        current_id = self._active_threads.get(conversation_id)
        from doudou.channels.cli_threads import select_thread_picker

        try:
            selected_id = await asyncio.to_thread(
                select_thread_picker,
                threads,
                current=current_id,
                timezone_name=self.runner.settings.app.runtime.timezone,
            )
        except (EOFError, KeyboardInterrupt):
            self.console.print()
            return
        except Exception as exc:
            logger.warning("cli.thread_dialog_failed", error=str(exc))
            self.console.print(f"[yellow]打开会话选择器失败：{escape(str(exc))}[/yellow]")
            return

        if selected_id is None:
            return
        selected = next((item for item in threads if item.thread_id == selected_id), None)
        if selected is None:
            return
        self.select_thread(conversation_id, selected.thread_id)
        await self.show_thread_preview(selected.thread_id)

    async def _print_tools(self) -> None:
        table = Table(title="已装载的工具")
        table.add_column("名称", style="bold")
        table.add_column("分组", style="dim")
        table.add_column("副作用", justify="center")
        table.add_column("需确认", justify="center")
        table.add_column("说明")
        for info in await self.runner.list_tool_infos():
            table.add_row(
                info.name,
                info.group,
                "是" if info.side_effects else "—",
                "是" if info.requires_approval else "—",
                description_summary(info.description),
            )
        self.console.print(table)


def make_approval_hook(console: Console) -> ApprovalHook:
    """构造「在终端里询问是否执行工具」的确认回调。

    是模块级函数而非 :class:`CliChannel` 的方法，因为它需要在
    ``AgentRunner`` 之前构造（``ReactAgent`` 在创建时就固定了回调）。
    """

    async def _confirm(request: ToolApprovalRequest) -> bool:
        args = _format_args(request.args)
        prompt = f"是否执行工具 {request.tool_name}{args}？（第 {request.step} 步）"
        try:
            async with _suspend_escape_monitor(console):
                return await asyncio.to_thread(Confirm.ask, prompt, console=console)
        except (EOFError, KeyboardInterrupt):
            console.print("[yellow]已取消确认，视为拒绝。[/yellow]")
            return False

    return _confirm


def make_auto_approve_hook(console: Console) -> ApprovalHook:
    """构造「一律同意」的确认回调，对应 ``--no-confirm``。

    ``--no-confirm`` 的字面意思是「别问我」，所以默认执行而不是拒绝 ——
    否则这个开关等于把有副作用的工具全禁掉，没有任何用处。
    代价是它同时也放开了破坏性操作，因此每次都打一条日志留痕。
    """

    async def _approve(request: ToolApprovalRequest) -> bool:
        logger.info(
            "cli.tool_auto_approved",
            tool=request.tool_name,
            step=request.step,
            call_id=request.call_id,
            args=request.args,
        )
        console.print(
            f"[yellow]· 已按 --no-confirm 自动同意执行 {request.tool_name}"
            f"{_format_args(request.args)}[/yellow]"
        )
        return True

    return _approve


def _fence_marker(stripped: str) -> tuple[str, int] | None:
    """识别 CommonMark 围栏代码块起始/结束行，返回 ``(字符, 长度)``。"""
    if not stripped or stripped[0] not in ("`", "~"):
        return None
    char = stripped[0]
    length = 0
    while length < len(stripped) and stripped[length] == char:
        length += 1
    if length < 3:
        return None
    return char, length


def _split_completed_blocks(text: str) -> tuple[str, str]:
    """切出已完结、可安全固化打印的 Markdown 顶层块，保留末尾仍在流式输出的块。

    只在不处于围栏代码块内部、且遇到空行时切分，避免把代码块、列表或表格从中间截断。
    """
    lines = text.splitlines(keepends=True)
    fence_char: str | None = None
    fence_len = 0
    seen_content = False
    split_pos = 0
    pos = 0

    for line in lines:
        pos += len(line)
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        marker = _fence_marker(stripped) if indent <= 3 else None
        if marker is not None:
            char, length = marker
            rest = stripped[length:]
            if fence_char is None:
                # CommonMark 规则：反引号围栏的 info string 不能包含反引号（避免误判行内代码）。
                if char == "`" and "`" in rest:
                    seen_content = True
                    continue
                fence_char = char
                fence_len = length
                seen_content = True
                continue
            if char == fence_char and length >= fence_len and rest.strip() == "":
                fence_char = None
                fence_len = 0
                continue

        if fence_char is not None:
            continue

        if line.strip() == "":
            if seen_content:
                split_pos = pos
        else:
            seen_content = True

    if split_pos == 0:
        return "", text
    return text[:split_pos], text[split_pos:]


def description_summary(text: str, limit: int = 44) -> str:
    """取说明首行并截断，供终端表格显示。"""
    stripped = text.strip()
    if not stripped:
        return ""
    return truncate(stripped.splitlines()[0].strip(), limit)


def _format_args(args: dict[str, Any]) -> str:
    if not args:
        return ""
    rendered = ", ".join(f"{key}={value!r}" for key, value in args.items())
    return f"({truncate(rendered, 120)})"


def render_threads_table(
    console: Console,
    threads: Sequence[ThreadInfo],
    *,
    current_thread_id: str | None = None,
    timezone_name: str = "UTC",
) -> None:
    """以表格列出最近的历史会话。"""
    table = Table(title="历史会话")
    table.add_column("编号", justify="right", style="cyan")
    table.add_column("会话 ID", style="bold")
    table.add_column("摘要")
    table.add_column("渠道", style="dim")
    table.add_column("消息数", justify="right")
    table.add_column("更新时间", style="dim")
    for idx, item in enumerate(threads, start=1):
        is_current = bool(current_thread_id and item.thread_id == current_thread_id)
        marker = f"[green]* {idx}[/green]" if is_current else str(idx)
        table.add_row(
            marker,
            item.thread_id,
            truncate(item.preview, 32) if item.preview else "—",
            item.channel or "—",
            str(item.message_count),
            format_thread_time(item.updated_at, timezone_name),
        )
    console.print(table)


def resolve_thread_choice(threads: Sequence[ThreadInfo], choice: str) -> ThreadInfo | None:
    """根据用户输入的 1-based 编号或 thread_id（含唯一前缀）解析目标会话。"""
    raw = choice.strip()
    if not raw:
        return None
    if raw.isdigit():
        index = int(raw)
        if 1 <= index <= len(threads):
            return threads[index - 1]
        return None
    for item in threads:
        if item.thread_id == raw:
            return item
    if len(raw) >= 4:
        matches = [item for item in threads if item.thread_id.startswith(raw)]
        if len(matches) == 1:
            return matches[0]
    return None


def print_thread_preview(
    console: Console, messages: Sequence[BaseMessage], *, max_items: int = 4
) -> None:
    """打印所选会话最近几轮的用户/助手对话预览。"""
    turns: list[tuple[str, str]] = []
    for msg in messages:
        if msg.type not in {"human", "ai"}:
            continue
        text = message_preview(msg.content, max_chars=80)
        if not text:
            continue
        label = "你" if msg.type == "human" else "助手"
        turns.append((label, text))
    if not turns:
        console.print("[dim]（该会话暂无历史对话内容）[/dim]")
        return
    for label, preview in turns[-max_items:]:
        console.print(f"[dim]  {label}：{preview}[/dim]")


def _usage_text(usage: dict[str, int]) -> str:
    parts = [f"{key}={value}" for key, value in usage.items() if key.endswith("_tokens")]
    return "、".join(parts) if parts else "无用量统计"


__all__ = [
    "DEFAULT_CONVERSATION",
    "CliChannel",
    "CliImageError",
    "description_summary",
    "load_image_file",
    "load_image_files",
    "make_approval_hook",
    "make_auto_approve_hook",
    "print_thread_preview",
    "render_threads_table",
    "resolve_thread_choice",
]
