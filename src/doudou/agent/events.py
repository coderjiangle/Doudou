"""Agent 运行时事件：ReAct 循环对外暴露的统一输出格式。

放在 ``agent`` 层是因为它是 Agent 的「产品」：``gateway``、``channels``、``api``
都消费它，但 ``agent`` 不反向依赖它们（见 AGENTS.md 的分层约定）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

#: 事件类型。
#:
#: - ``run_start``    一次运行开始
#: - ``step_start``   进入新一轮「推理」
#: - ``text_delta``   模型输出的增量文本
#: - ``reasoning_delta`` 模型返回的增量思考内容，与答复正文分离
#: - ``tool_call``    即将执行某个工具
#: - ``approval``     该工具需要人工确认，这是确认结果（同意 / 拒绝）
#: - ``tool_result``  工具执行结束（成功或失败）
#: - ``step_end``     本步结束（携带本步 LLM / 工具 / 确认耗时）
#: - ``run_end``      运行结束，``text`` 为最终答复
#: - ``error``        运行以错误终止
EventType = Literal[
    "run_start",
    "step_start",
    "text_delta",
    "reasoning_delta",
    "tool_call",
    "approval",
    "tool_result",
    "step_end",
    "run_end",
    "error",
]


@dataclass(slots=True)
class RunEvent:
    """ReAct 循环产生的单条事件。

    这是一个扁平的结构：CLI 直接渲染它，飞书卡片与 SSE 各自决定怎么用。
    """

    type: EventType
    #: 文本载荷：``text_delta`` / ``reasoning_delta`` 为增量，``run_end`` 为完整答复。
    text: str = ""
    #: 第几步（从 1 开始）；``run_start`` 为 0。
    step: int = 0
    thread_id: str | None = None

    # ---- 工具相关 ----
    tool_name: str | None = None
    tool_call_id: str | None = None
    tool_args: dict[str, Any] | None = None
    #: 工具返回内容（成功为结果，失败为错误说明）。
    result: str | None = None
    tool_ok: bool = True
    #: 工具耗时（秒）：``tool_result`` 为单个工具，``step_end``/``run_end`` 为工具墙钟耗时。
    tool_elapsed: float | None = None

    # ---- 统计 ----
    #: LLM 推理耗时（秒）：``step_end`` 为单步，``run_end`` 为本轮累计。
    llm_elapsed: float | None = None
    #: 首字/首包延迟（秒）：``step_end`` 为单步 TTFT，``run_end`` 为首步 TTFT。
    ttft: float | None = None
    #: 人工确认等待耗时（秒，不含实际工具执行）。
    approval_elapsed: float | None = None
    #: 累计 token 用量，形如 ``{"input_tokens": 12, "output_tokens": 34}``。
    usage: dict[str, int] = field(default_factory=dict)

    @classmethod
    def run_start(cls, *, thread_id: str | None = None) -> RunEvent:
        return cls(type="run_start", thread_id=thread_id)

    @classmethod
    def step_start(cls, step: int, *, thread_id: str | None = None) -> RunEvent:
        return cls(type="step_start", step=step, thread_id=thread_id)

    @classmethod
    def text_delta(cls, text: str, *, step: int, thread_id: str | None = None) -> RunEvent:
        return cls(type="text_delta", text=text, step=step, thread_id=thread_id)

    @classmethod
    def reasoning_delta(cls, text: str, *, step: int, thread_id: str | None = None) -> RunEvent:
        return cls(type="reasoning_delta", text=text, step=step, thread_id=thread_id)

    @classmethod
    def tool_call(
        cls,
        *,
        step: int,
        name: str,
        call_id: str,
        args: dict[str, Any] | None,
        thread_id: str | None = None,
    ) -> RunEvent:
        return cls(
            type="tool_call",
            step=step,
            tool_name=name,
            tool_call_id=call_id,
            tool_args=args,
            thread_id=thread_id,
        )

    @classmethod
    def approval(
        cls,
        *,
        step: int,
        name: str,
        call_id: str,
        approved: bool,
        reason: str = "",
        approval_elapsed: float | None = None,
        thread_id: str | None = None,
    ) -> RunEvent:
        """人工确认的结果。

        为什么要单独一个事件而不是塞进 ``tool_result``：审计要回答的是
        「这次操作**有没有经过人**」，而工具结果只能说明「执行成功了没」——
        被拒绝的调用同样是 ``ok=False``，和参数错误、超时混在一起分不清。
        ``tool_ok`` 这里表示「是否获批」，不是「是否执行成功」。
        """
        return cls(
            type="approval",
            step=step,
            tool_name=name,
            tool_call_id=call_id,
            tool_ok=approved,
            text=reason,
            approval_elapsed=approval_elapsed,
            thread_id=thread_id,
        )

    @classmethod
    def tool_result(
        cls,
        *,
        step: int,
        name: str,
        call_id: str,
        result: str,
        ok: bool = True,
        elapsed: float | None = None,
        thread_id: str | None = None,
    ) -> RunEvent:
        return cls(
            type="tool_result",
            step=step,
            tool_name=name,
            tool_call_id=call_id,
            result=result,
            tool_ok=ok,
            tool_elapsed=elapsed,
            thread_id=thread_id,
        )

    @classmethod
    def step_end(
        cls,
        step: int,
        *,
        llm_elapsed: float | None = None,
        ttft: float | None = None,
        tool_elapsed: float | None = None,
        approval_elapsed: float | None = None,
        thread_id: str | None = None,
    ) -> RunEvent:
        """单步结束，记录本步模型推理、首字延迟与工具墙钟耗时。"""
        return cls(
            type="step_end",
            step=step,
            llm_elapsed=llm_elapsed,
            ttft=ttft,
            tool_elapsed=tool_elapsed,
            approval_elapsed=approval_elapsed,
            thread_id=thread_id,
        )

    @classmethod
    def run_end(
        cls,
        text: str,
        *,
        step: int,
        usage: dict[str, int] | None = None,
        llm_elapsed: float | None = None,
        ttft: float | None = None,
        tool_elapsed: float | None = None,
        approval_elapsed: float | None = None,
        thread_id: str | None = None,
    ) -> RunEvent:
        return cls(
            type="run_end",
            text=text,
            step=step,
            usage=usage or {},
            llm_elapsed=llm_elapsed,
            ttft=ttft,
            tool_elapsed=tool_elapsed,
            approval_elapsed=approval_elapsed,
            thread_id=thread_id,
        )

    @classmethod
    def error(cls, message: str, *, step: int = 0, thread_id: str | None = None) -> RunEvent:
        return cls(type="error", text=message, step=step, thread_id=thread_id)


@dataclass(slots=True)
class ToolOutcome:
    """内部用：一次工具调用的完整结果。"""

    call_id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    content: str = ""
    ok: bool = True
    elapsed: float | None = None
    #: 实际执行起止时间戳（``perf_counter``），用于并发时精确合并墙钟耗时。
    started_at: float | None = None
    finished_at: float | None = None
    #: 该工具是否需要人工确认，以及结果。``None`` = 不需要确认（没问过）。
    approval: bool | None = None
    approval_reason: str = ""
    approval_elapsed: float | None = None
    approval_started_at: float | None = None
    approval_finished_at: float | None = None


__all__ = ["EventType", "RunEvent", "ToolOutcome"]
