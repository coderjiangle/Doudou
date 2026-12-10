"""投递目标：创建时定范围，触发时解析在线目标。

规则：

* 在**飞书群**里建的任务 → 只推回那个群（防止串群泄密）；
* 其余个人任务（**飞书私聊 / CLI / 语音 / Web**）→ 记为 ``broadcast``，到点时只跑一次模型，
  再广播给当前所有在线个人通道（在线 CLI、在线语音、已绑定私聊的飞书）；若全部离线则跳过本次。
"""

from __future__ import annotations

from doudou.channels.base import InboundMessage
from doudou.observability.logging import get_logger
from doudou.scheduler.store import SchedulerStore
from doudou.scheduler.types import ScheduledTask

logger = get_logger(__name__)

#: 个人任务广播目标标识：到点后向所有在线个人通道扇出推送。
BROADCAST_CHANNEL = "broadcast"
#: 飞书通道名（用于群聊定向推送与私聊目标记录/解析）。
PUSH_CHANNEL = "feishu"
#: 飞书的私聊对话类型。
P2P_CHAT_TYPES = ("p2p",)


def is_group_chat(inbound: InboundMessage) -> bool:
    """是否是群聊会话（群任务必须定向只推回原群，不参与个人广播）。"""
    return str(inbound.raw.get("chat_type") or "").lower() == "group"


def creation_target(inbound: InboundMessage) -> tuple[str, str | None]:
    """按创建者所在会话决定投递坐标 ``(channel, conversation_id)``。

    飞书群聊定向返回 ``("feishu", chat_id)``；其余个人会话统一返回
    ``("broadcast", None)``，触发时自动推送给全部在线个人通道。
    """
    if inbound.channel == PUSH_CHANNEL and is_group_chat(inbound):
        return PUSH_CHANNEL, inbound.conversation_id
    return BROADCAST_CHANNEL, None


def is_broadcast_task(task: ScheduledTask) -> bool:
    """是否是面向全部在线个人通道的广播任务（兼容旧库中 ``conversation_id=None`` 记录）。"""
    return task.channel == BROADCAST_CHANNEL or not task.conversation_id


def is_private_chat(inbound: InboundMessage) -> bool:
    """是否是飞书私聊（用于决定要不要记「用户 → 私聊会话」绑定）。"""
    chat_type = str(inbound.raw.get("chat_type") or "p2p")
    return chat_type in P2P_CHAT_TYPES


class TargetRecorder:
    """飞书私聊到达时记下「用户 → 那条私聊会话」的映射。

    挂到 ``MessageRouter.on_inbound``：个人广播任务触发时靠它定位飞书私聊投递目标。
    """

    def __init__(self, store: SchedulerStore) -> None:
        self.store = store

    async def record(self, inbound: InboundMessage) -> None:
        if inbound.channel != PUSH_CHANNEL or not inbound.user_id:
            return
        if not is_private_chat(inbound):
            return
        await self.store.remember_target(
            channel=inbound.channel,
            user_id=inbound.user_id,
            conversation_id=inbound.conversation_id,
        )
        logger.debug(
            "scheduler.target_recorded",
            channel=inbound.channel,
            user_id=inbound.user_id,
            conversation_id=inbound.conversation_id,
        )


async def resolve_delivery(
    store: SchedulerStore, task: ScheduledTask, *, owner_user_id: str | None
) -> tuple[str, str] | None:
    """解析单渠道投递坐标（群聊任务或飞书私聊）；解析不到返回 ``None``。"""
    if task.conversation_id:
        return task.channel, task.conversation_id
    channel = PUSH_CHANNEL if task.channel == BROADCAST_CHANNEL else task.channel
    resolved = await store.resolve_target(channel=channel, owner_user_id=owner_user_id)
    if not resolved:
        logger.info(
            "scheduler.target_unresolved",
            task_id=task.task_id,
            channel=channel,
            hint="没有可推送的私聊目标：让用户先私聊机器人，或配置 scheduler.owner_user_id",
        )
        return None
    return channel, resolved


__all__ = [
    "BROADCAST_CHANNEL",
    "P2P_CHAT_TYPES",
    "PUSH_CHANNEL",
    "TargetRecorder",
    "creation_target",
    "is_broadcast_task",
    "is_group_chat",
    "is_private_chat",
    "resolve_delivery",
]
