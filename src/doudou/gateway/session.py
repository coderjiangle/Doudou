"""Session and thread identity: mapping, locking, idle expiry.

进程内实现：单进程部署够用。多副本部署时需要把映射下沉到 ``storage``
并换成分布式锁。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from time import monotonic

from doudou.observability.logging import get_logger

logger = get_logger(__name__)

_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]+")


@dataclass(slots=True)
class SessionRecord:
    """一个外部会话的映射记录。"""

    conversation_id: str
    channel: str
    thread_id: str
    created_at: float


class SessionStore:
    """生成 ``thread_id`` 并维护「外部通道会话 → thread_id」的映射。

    ``thread_id`` 统一采用 ``<channel>-<8位随机>`` 的简洁形式（如 ``cli-a1b2c3d4``、
    ``feishu-9f8e7d6c``）；只有传入了非空 ``conversation_id``（如飞书 ``chat_id``）
    时才写入映射表，本地通道不产生无意义的假绑定。
    """

    def __init__(self, *, idle_timeout: float | None = None) -> None:
        self._records: dict[tuple[str, str], SessionRecord] = {}
        self._idle_timeout = idle_timeout

    # ---------------------------------------------------------------- 查询

    def get(self, conversation_id: str, *, channel: str = "cli") -> str | None:
        if not conversation_id:
            return None
        self._expire()
        record = self._records.get((channel, conversation_id))
        return record.thread_id if record else None

    def get_or_create(self, conversation_id: str = "", *, channel: str = "cli") -> str:
        """取已有 thread_id；不存在、已过期或无外部会话标识时创建新 thread。"""
        existing = self.get(conversation_id, channel=channel)
        if existing is not None:
            return existing
        return self.create(conversation_id, channel=channel)

    def create(self, conversation_id: str = "", *, channel: str = "cli") -> str:
        """强制创建新 thread（``/new``）；仅当 ``conversation_id`` 非空时记录映射。"""
        thread_id = self.make_thread_id(channel)
        if conversation_id:
            self._records[(channel, conversation_id)] = SessionRecord(
                conversation_id=conversation_id,
                channel=channel,
                thread_id=thread_id,
                created_at=monotonic(),
            )
        logger.debug(
            "session.created",
            channel=channel,
            conversation_id=conversation_id or None,
            thread_id=thread_id,
        )
        return thread_id

    def list_records(self) -> list[SessionRecord]:
        self._expire()
        return sorted(self._records.values(), key=lambda item: (item.channel, item.conversation_id))

    def clear(self) -> None:
        self._records.clear()

    def remove_thread(self, thread_id: str) -> int:
        """删除指向该 thread 的映射（删会话时调用），返回删除条数。"""
        keys = [key for key, record in self._records.items() if record.thread_id == thread_id]
        for key in keys:
            del self._records[key]
        return len(keys)

    # ---------------------------------------------------------------- 内部

    def _expire(self) -> None:
        if not self._idle_timeout:
            return
        now = monotonic()
        expired = [
            key
            for key, record in self._records.items()
            if now - record.created_at > self._idle_timeout
        ]
        for key in expired:
            del self._records[key]

    @staticmethod
    def make_thread_id(channel: str) -> str:
        """统一生成 ``<channel>-<8位随机>`` 形式的 ``thread_id``。"""
        safe_channel = _UNSAFE.sub("-", channel).strip("-") or "channel"
        suffix = uuid.uuid4().hex[:8]
        return f"{safe_channel}-{suffix}"


__all__ = ["SessionRecord", "SessionStore"]
