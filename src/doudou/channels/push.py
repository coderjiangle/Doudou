"""服务端主动推送中心：向在线的客户端通道（CLI / Voice）广播消息。

定位于通用推送底座，供定时任务（``scheduled``）以及后续内部自主时钟（``proactive``）
共同复用。Web 通道暂不支持主动推送。

设计要点：
- **通道级在线感知**：客户端建立 SSE 订阅即视为在线，断开自动摘除；
- **非阻塞背压**：每个订阅者拥有有界队列，队满时丢弃最旧一条，避免慢客户端拖垮 ``serve``；
- **优雅停机**：:meth:`PushHub.close` 向所有在线订阅者投递哨兵 ``None``，确保 ``uvicorn``
  停机时不会因长连接挂起。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from doudou.observability.logging import get_logger

logger = get_logger(__name__)

#: 当前支持服务端 SSE 主动推送的客户端通道集合（Web 暂不支持）。
PUSH_CLIENT_CHANNELS = frozenset({"cli", "voice"})

#: 单个订阅者的有界队列容量。
DEFAULT_QUEUE_SIZE = 64


@dataclass(frozen=True, slots=True)
class PushEvent:
    """一条服务端主动推送给客户端的消息。"""

    #: 来源类型：``scheduled``（定时任务）或未来 ``proactive``（自主时钟）等。
    source: str
    #: 简短标题（如定时任务名）。
    title: str
    #: 最终要呈现或播报给用户的正文。
    text: str
    #: 实际投递的目标通道（``cli`` / ``voice``）。
    channel: str
    task_id: str | None = None
    thread_id: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "title": self.title,
            "text": self.text,
            "channel": self.channel,
            "task_id": self.task_id,
            "thread_id": self.thread_id,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PushEvent:
        return cls(
            source=str(data.get("source") or "scheduled"),
            title=str(data.get("title") or ""),
            text=str(data.get("text") or ""),
            channel=str(data.get("channel") or ""),
            task_id=str(data["task_id"]) if data.get("task_id") else None,
            thread_id=str(data["thread_id"]) if data.get("thread_id") else None,
            created_at=str(data.get("created_at") or datetime.now(UTC).isoformat()),
        )


class PushHub:
    """进程内客户端推送中心（按通道维护在线 SSE 订阅队列）。"""

    def __init__(self, *, max_queue_size: int = DEFAULT_QUEUE_SIZE) -> None:
        self._max_queue_size = max(1, max_queue_size)
        self._subscribers: dict[str, set[asyncio.Queue[PushEvent | None]]] = {}
        self._closed = False

    def is_supported(self, channel: str) -> bool:
        return channel in PUSH_CLIENT_CHANNELS

    def online_channels(self) -> list[str]:
        """返回当前至少有一个在线订阅者的通道名列表（按名称排序）。"""
        return sorted(ch for ch, queues in self._subscribers.items() if queues)

    def subscriber_count(self, channel: str | None = None) -> int:
        if channel is not None:
            return len(self._subscribers.get(channel, ()))
        return sum(len(queues) for queues in self._subscribers.values())

    def has_subscribers(self, channel: str | None = None) -> bool:
        return self.subscriber_count(channel) > 0

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[asyncio.Queue[PushEvent | None]]:
        """登记一条在线客户端订阅；退出上下文时自动注销。"""
        if not self.is_supported(channel):
            supported = " / ".join(sorted(PUSH_CLIENT_CHANNELS))
            raise ValueError(f"不支持的推送通道 {channel!r}（当前仅支持：{supported}）。")

        queue: asyncio.Queue[PushEvent | None] = asyncio.Queue(maxsize=self._max_queue_size)
        if self._closed:
            queue.put_nowait(None)
            yield queue
            return

        bucket = self._subscribers.setdefault(channel, set())
        bucket.add(queue)
        logger.info("push.subscribed", channel=channel, subscribers=len(bucket))
        try:
            yield queue
        finally:
            bucket.discard(queue)
            if not bucket:
                self._subscribers.pop(channel, None)
            logger.info("push.unsubscribed", channel=channel, subscribers=len(bucket))

    def publish(self, channel: str, event: PushEvent) -> int:
        """向指定通道的所有在线订阅者投递一条事件，返回成功入队的订阅数。"""
        queues = list(self._subscribers.get(channel, ()))
        if not queues:
            return 0

        delivered = 0
        for queue in queues:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                logger.warning("push.queue_overflow", channel=channel, source=event.source)
            try:
                queue.put_nowait(event)
                delivered += 1
            except asyncio.QueueFull:
                continue

        logger.info(
            "push.published",
            channel=channel,
            source=event.source,
            title=event.title,
            delivered=delivered,
            text_chars=len(event.text),
        )
        return delivered

    def broadcast(
        self,
        *,
        source: str,
        title: str,
        text: str,
        task_id: str | None = None,
        thread_id: str | None = None,
        channels: Iterable[str] | None = None,
    ) -> list[str]:
        """向所有在线（或指定）客户端通道广播同一条内容，返回实际投递到的通道列表。"""
        targets = (
            [ch for ch in channels if ch in PUSH_CLIENT_CHANNELS]
            if channels is not None
            else self.online_channels()
        )
        sent_channels: list[str] = []
        created_at = datetime.now(UTC).isoformat()
        for ch in targets:
            event = PushEvent(
                source=source,
                title=title,
                text=text,
                channel=ch,
                task_id=task_id,
                thread_id=thread_id,
                created_at=created_at,
            )
            if self.publish(ch, event) > 0:
                sent_channels.append(ch)
        return sent_channels

    def close(self) -> None:
        """关闭推送中心并唤醒所有等待中的 SSE 订阅者，避免停机阻塞。"""
        self._closed = True
        for queues in list(self._subscribers.values()):
            for queue in list(queues):
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait(None)
                except asyncio.QueueFull:
                    pass
        logger.debug("push.closed")


__all__ = ["DEFAULT_QUEUE_SIZE", "PUSH_CLIENT_CHANNELS", "PushEvent", "PushHub"]
