"""Server-to-client SSE push stream for CLI and Voice channels."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from sse_starlette.sse import EventSourceResponse

from doudou.api.deps import StateDep
from doudou.channels.push import PUSH_CLIENT_CHANNELS
from doudou.observability.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(tags=["push"])

#: 空闲保活心跳间隔（秒），防止本地代理或连接池静默断开长连接。
PUSH_KEEPALIVE_SECONDS = 25.0


@router.get("/push/stream", summary="订阅服务端主动推送流（SSE，仅支持 cli / voice）")
async def push_stream(
    request: Request,
    state: StateDep,
    channel: str = Query(..., description="客户端通道标识（cli 或 voice；web 暂不支持）。"),
) -> EventSourceResponse:
    """建立持久 SSE 连接，接收定时任务与后续自主行动推送。"""
    normalized = channel.strip().lower()
    if normalized not in PUSH_CLIENT_CHANNELS:
        supported = " / ".join(sorted(PUSH_CLIENT_CHANNELS))
        raise HTTPException(
            status_code=400,
            detail=f"不支持的推送通道 {channel!r}（当前仅支持：{supported}，web 暂不支持）。",
        )

    hub = state.push_hub

    async def event_generator() -> AsyncIterator[dict[str, Any]]:
        async with hub.subscribe(normalized) as queue:
            yield {
                "event": "connected",
                "data": json.dumps({"channel": normalized}, ensure_ascii=False),
            }
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=PUSH_KEEPALIVE_SECONDS)
                except TimeoutError:
                    yield {"event": "ping", "data": "{}"}
                    continue
                if item is None:
                    break
                yield {
                    "event": "push",
                    "data": json.dumps(item.as_dict(), ensure_ascii=False),
                }

    return EventSourceResponse(event_generator())


__all__ = ["PUSH_KEEPALIVE_SECONDS", "router"]
