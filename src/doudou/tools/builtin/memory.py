"""Long-term memory write-back tool.

只提供一个工具：``remember``。**读**不需要工具 —— 记忆是在 Agent 构造时
就注入提示词的，模型本来就看得见，再给一个 ``recall`` 只会浪费一次调用。

写记忆是**有副作用**的操作（``side_effects=True``），因此默认需要人工确认。
在飞书/HTTP 这类没有确认通道的场景下会被拒绝：
没人能同意的时候，不该替用户往长期记忆里写东西。

没有配置记忆文件时不注册工具（延续「依赖不满足就不注册」）。
"""

from __future__ import annotations

from collections.abc import Sequence

from langchain_core.tools import BaseTool, tool

from doudou.agent.memory import MAX_FACT_CHARS, MemoryStore
from doudou.config.loader import Settings
from doudou.observability.logging import get_logger
from doudou.tools.decorators import annotate

logger = get_logger(__name__)

GROUP = "memory"


def build_tools(
    settings: Settings,
    *,
    store: MemoryStore | None = None,
) -> Sequence[BaseTool]:
    """构造记忆工具；没有配置记忆文件时返回空列表。"""
    memory = store if store is not None else MemoryStore(settings)
    if not memory.enabled:
        logger.debug("tools.memory_skipped", reason="agent.memory_files is empty")
        return []

    target = memory.target

    @tool
    def remember(fact: str, replace: list[str] | None = None) -> str:
        """把一条关于用户的长期事实记入长期记忆，并可淘汰同类的旧记录。

        Args:
            fact: 要记住的新事实，一句话。例如「当前用户身份是乐哥，希望被称呼为乐哥」
                「用户偏好中文回复」「用户在做 Doudou 这个项目」。
            replace: 可选，需要从 ``## 助手记录`` 中淘汰的旧条目原句或关键片段列表
                （每项至少 2 个字）。调用前**必须先核对**系统提示词里的 ``## 长期记忆``：
                若存在与新事实同类冲突或已过时的旧记录（例如之前记的是「爸爸」，
                现在改为「乐哥」；或常驻城市、偏好变更），把旧条目放入本列表，
                工具会先删除旧条目再写入新事实。

        Returns:
            写入结果与已淘汰的旧记录清单。

        适用场景：当用户透露或变更身份/称呼、职业背景、长期项目、沟通偏好或明确要求记住某事时，
        **应主动调用本工具**，不要只口头答应。不要记录一次性临时任务、密码或密钥。
        """
        result = memory.record(fact, replace=replace or ())
        lines = [f"已记住：{result.written}"]
        if result.removed:
            lines.append(f"已淘汰 {len(result.removed)} 条旧记录：")
            lines.extend(result.removed)
        elif result.deduped:
            lines.append("（已去重并刷新日期）")
        if result.unmatched_replace:
            joined = "、".join(repr(item) for item in result.unmatched_replace)
            lines.append(
                "提示：以下待淘汰项未匹配到 ## 助手记录 中的旧条目"
                f"（可能已删除或位于只读区）：{joined}"
            )
        if target:
            lines.append(f"（写入 {target}；本轮后续对话已生效）")
        return "\n".join(lines)

    annotate(remember, group=GROUP, side_effects=True)
    return [remember]


__all__ = ["GROUP", "MAX_FACT_CHARS", "build_tools"]
