"""服务端主动推送（PushHub / SSE / 调度多通道广播 / CLI & Voice 接收）。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from io import StringIO

import httpx
import numpy as np
import pytest
from rich.console import Console

from doudou.agent.events import RunEvent
from doudou.api.app import create_app
from doudou.channels.base import EventSink, InboundMessage, OutboundMessage
from doudou.channels.cli_channel import CliChannel
from doudou.channels.push import PushEvent, PushHub
from doudou.channels.voice.assistant import VoiceAssistant
from doudou.channels.voice.detector import WakeCommandDetector
from doudou.cli.remote import RemoteAgentRunner
from doudou.config.loader import Settings
from doudou.scheduler.runtime import SchedulerRuntime
from doudou.scheduler.store import MemorySchedulerStore
from doudou.scheduler.types import ScheduledTask

# --------------------------------------------------------------------------- PushHub


async def test_push_hub_subscribe_broadcast_and_close() -> None:
    hub = PushHub(max_queue_size=2)
    assert hub.online_channels() == []

    async with hub.subscribe("cli") as cli_q, hub.subscribe("voice") as voice_q:
        assert hub.online_channels() == ["cli", "voice"]
        sent = hub.broadcast(source="scheduled", title="喝水", text="该喝水啦", task_id="t-1")
        assert sent == ["cli", "voice"]

        cli_evt = cli_q.get_nowait()
        voice_evt = voice_q.get_nowait()
        assert cli_evt is not None and cli_evt.channel == "cli" and cli_evt.text == "该喝水啦"
        assert voice_evt is not None and voice_evt.channel == "voice" and voice_evt.title == "喝水"

        # 队列满时丢弃最旧一条，不阻塞发布
        hub.publish("cli", PushEvent(source="scheduled", title="1", text="a", channel="cli"))
        hub.publish("cli", PushEvent(source="scheduled", title="2", text="b", channel="cli"))
        hub.publish("cli", PushEvent(source="scheduled", title="3", text="c", channel="cli"))
        assert cli_q.qsize() == 2
        first = cli_q.get_nowait()
        assert first is not None and first.title == "2"

        hub.close()
        assert voice_q.get_nowait() is None

    assert hub.online_channels() == []


async def test_push_hub_rejects_web_channel() -> None:
    hub = PushHub()
    with pytest.raises(ValueError, match="不支持的推送通道"):
        async with hub.subscribe("web"):
            pass


# --------------------------------------------------------------------------- 调度单次执行 + 扇出广播


class _StreamingRouter:
    """模拟真实 MessageRouter：把一次运行事件流喂给 sink.deliver。"""

    def __init__(self, reply: str = "记得站会！") -> None:
        self.reply = reply
        self.calls: list[InboundMessage] = []

    async def run_now(self, message: InboundMessage, sink: EventSink) -> None:
        self.calls.append(message)

        async def _events() -> AsyncIterator[RunEvent]:
            yield RunEvent.run_start(thread_id="th-1")
            yield RunEvent.text_delta(self.reply, step=1, thread_id="th-1")
            yield RunEvent.run_end(self.reply, step=1, thread_id="th-1")

        await sink.deliver(message, _events())


class _RecordingFeishuSink:
    name = "feishu"

    def __init__(self) -> None:
        self.delivered_texts: list[str] = []

    async def send(self, message: OutboundMessage) -> None:
        self.delivered_texts.append(message.text)

    async def deliver(self, message: InboundMessage, events: AsyncIterator[RunEvent]) -> None:
        _ = message
        parts: list[str] = []
        async for event in events:
            if event.type == "text_delta" and event.text:
                parts.append(event.text)
        self.delivered_texts.append("".join(parts))


def _due_task(*, channel: str = "broadcast", conversation_id: str | None = None) -> ScheduledTask:
    return ScheduledTask(
        task_id="task-b1",
        name="站会提醒",
        prompt="提醒我开站会",
        kind="every",
        expr="1d",
        timezone=None,
        channel=channel,
        conversation_id=conversation_id,
        enabled=True,
        next_run_at=datetime.now(UTC) - timedelta(seconds=1),
    )


async def test_personal_task_runs_once_and_fans_out_to_all_online_channels() -> None:
    """飞书私聊 + CLI + Voice 同时在线时：只跑 1 次模型，三个通道全部收到。"""
    store = MemorySchedulerStore()
    await store.remember_target(channel="feishu", user_id="ou_1", conversation_id="oc_p2p")
    await store.create(_due_task())

    hub = PushHub()
    feishu = _RecordingFeishuSink()
    router = _StreamingRouter("汪！该开站会啦")
    runtime = SchedulerRuntime(
        store=store,
        router=router,  # type: ignore[arg-type]
        channels=[feishu],  # type: ignore[list-item]
        push_hub=hub,
    )

    async with hub.subscribe("cli") as cli_q, hub.subscribe("voice") as voice_q:
        assert await runtime.tick() == 1
        await runtime.drain()

        assert len(router.calls) == 1
        assert feishu.delivered_texts == ["汪！该开站会啦"]
        cli_evt = cli_q.get_nowait()
        voice_evt = voice_q.get_nowait()
        assert cli_evt is not None and cli_evt.text == "汪！该开站会啦"
        assert voice_evt is not None and voice_evt.text == "汪！该开站会啦"


async def test_personal_task_fires_when_only_cli_or_voice_is_online() -> None:
    """不启用飞书时，只要 CLI 或 Voice 在线就能正常触发并推送。"""
    store = MemorySchedulerStore()
    await store.create(_due_task())
    hub = PushHub()
    router = _StreamingRouter("喝口水休息一下")
    runtime = SchedulerRuntime(
        store=store,
        router=router,  # type: ignore[arg-type]
        channels=[],
        push_hub=hub,
    )

    async with hub.subscribe("voice") as voice_q:
        await runtime.tick()
        await runtime.drain()

        assert len(router.calls) == 1
        assert router.calls[0].channel == "voice"
        evt = voice_q.get_nowait()
        assert evt is not None and evt.channel == "voice" and evt.text == "喝口水休息一下"


async def test_group_task_only_targets_group_and_never_broadcasts_to_personal() -> None:
    """飞书群聊任务绝不能串流到个人 CLI / Voice。"""
    store = MemorySchedulerStore()
    await store.create(_due_task(channel="feishu", conversation_id="oc_group"))
    hub = PushHub()
    feishu = _RecordingFeishuSink()
    router = _StreamingRouter("群内公告")
    runtime = SchedulerRuntime(
        store=store,
        router=router,  # type: ignore[arg-type]
        channels=[feishu],  # type: ignore[list-item]
        push_hub=hub,
    )

    async with hub.subscribe("cli") as cli_q, hub.subscribe("voice") as voice_q:
        await runtime.tick()
        await runtime.drain()

        assert feishu.delivered_texts == ["群内公告"]
        assert cli_q.empty()
        assert voice_q.empty()


# --------------------------------------------------------------------------- SSE 端点与远程订阅


async def test_push_stream_endpoint_rejects_web(
    settings_factory: Callable[..., Settings],
) -> None:
    settings = settings_factory(
        config_yaml=(
            "model:\n  primary: scripted:demo\n"
            "storage:\n  history: memory\n"
            "mcp:\n  enabled: false\n"
            "scheduler:\n  enabled: false\n"
        )
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/v1/push/stream", params={"channel": "web"})
            assert resp.status_code == 400
            assert "web" in resp.text


async def test_remote_runner_subscribe_push_parses_sse(settings: Settings) -> None:
    body = (
        'event: connected\ndata: {"channel": "cli"}\n\n'
        "event: ping\ndata: {}\n\n"
        'event: push\ndata: {"source": "scheduled", "title": "喝水", '
        '"text": "记得喝水", "channel": "cli", "task_id": "t-1"}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/push/stream"
        assert request.url.params["channel"] == "cli"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runner = RemoteAgentRunner(settings, base_url="http://test/api/v1", client=client)
    received: list[PushEvent] = []
    async for event in runner.subscribe_push("cli", reconnect_delay=0.01):
        received.append(event)
        await runner.aclose()
        break

    await client.aclose()
    assert len(received) == 1
    assert received[0].title == "喝水"
    assert received[0].text == "记得喝水"


# --------------------------------------------------------------------------- CLI & Voice 客户端接收


async def test_cli_channel_renders_and_defers_push_events() -> None:
    class _PushRunner:
        model_label = "scripted:demo"
        tool_count = 0

        def __init__(self, events: list[PushEvent]) -> None:
            self._events = events

        async def subscribe_push(self, channel: str) -> AsyncIterator[PushEvent]:
            assert channel == "cli"
            for item in self._events:
                yield item

    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=100)
    ev1 = PushEvent(source="scheduled", title="晨报", text="早安消息", channel="cli")
    ev2 = PushEvent(source="scheduled", title="延后", text="忙完再看", channel="cli")
    channel = CliChannel(_PushRunner([ev1]), console=console, render_markdown=False)  # type: ignore[arg-type]

    # 空闲时直接渲染
    await channel._listen_push()
    assert "定时任务 · 晨报" in buf.getvalue()
    assert "早安消息" in buf.getvalue()

    # 忙碌时先暂存，忙完再刷出
    channel._busy = True
    channel._deferred_pushes.append(ev2)
    assert "忙完再看" not in buf.getvalue()
    channel._busy = False
    channel._flush_deferred_pushes()
    assert "忙完再看" in buf.getvalue()


async def test_voice_assistant_speaks_push_event_in_idle_standby(
    settings_factory: Callable[..., Settings],
) -> None:
    """语音助手待机时收到服务端推送，应通过 TTS 与音箱播报出来。"""
    settings = settings_factory(
        config_yaml=(
            "channels:\n  voice:\n    barge_in_enabled: false\n    cooldown_seconds: 0.0\n"
        )
    )
    pushed = PushEvent(source="scheduled", title="喝水", text="该喝水啦", channel="voice")

    class _VoicePushRunner:
        async def subscribe_push(self, channel: str) -> AsyncIterator[PushEvent]:
            assert channel == "voice"
            yield pushed

    class _QuietMic:
        def __init__(self) -> None:
            self._sent = 0

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        def drain(self) -> None:
            pass

        async def read_chunk(self) -> np.ndarray | None:
            self._sent += 1
            await asyncio.sleep(0.02)
            if self._sent <= 3:
                return np.zeros(512, dtype=np.float32)
            return None

    class _FakeSpeaker:
        def __init__(self) -> None:
            self.pcm_chunks: list[bytes] = []
            self.finished = 0

        async def start(self) -> None:
            pass

        async def write_pcm(self, pcm: bytes) -> None:
            self.pcm_chunks.append(pcm)

        async def finish(self) -> None:
            self.finished += 1

        async def abort(self) -> None:
            pass

    class _FakeTts:
        def __init__(self) -> None:
            self.spoken: list[str] = []

        async def stream_synthesize(
            self,
            text_chunks: AsyncIterator[str],
            on_audio: Callable[[bytes], object],
        ) -> None:
            async for chunk in text_chunks:
                self.spoken.append(chunk)
                await on_audio(b"\x01\x02")  # type: ignore[misc]

    class _NoWakeKws:
        def accept_chunk(self, chunk: np.ndarray) -> str:
            _ = chunk
            return ""

        def reset(self) -> None:
            pass

    class _NoVad:
        def accept_chunk(self, chunk: np.ndarray) -> list[np.ndarray]:
            _ = chunk
            return []

        def flush(self) -> list[np.ndarray]:
            return []

        def reset(self) -> None:
            pass

    class _DummyAsr:
        async def transcribe_wav(self, wav_bytes: bytes) -> object:
            _ = wav_bytes
            raise AssertionError("push 不应触发 ASR")

    buf = StringIO()
    speaker = _FakeSpeaker()
    tts = _FakeTts()
    detector = WakeCommandDetector(_NoWakeKws(), _NoVad())
    assistant = VoiceAssistant(
        settings,
        _VoicePushRunner(),  # type: ignore[arg-type]
        mic=_QuietMic(),
        speaker=speaker,
        detector=detector,
        asr=_DummyAsr(),  # type: ignore[arg-type]
        tts=tts,  # type: ignore[arg-type]
        console=Console(file=buf, force_terminal=False),
    )

    await assistant.run()

    assert tts.spoken == ["该喝水啦"]
    assert speaker.finished == 1
    assert "定时任务 · 喝水" in buf.getvalue()
