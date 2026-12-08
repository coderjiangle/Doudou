"""Long term memory: memory file discovery and updates.

记忆是**每轮都带**进提示词的内容（不像 Skill 只带索引），因此它的价值与代价都很直接：

* 价值 —— 「我喜欢用中文」「别给我贴原文」这类偏好不必每次重申；
* 代价 —— 每多 1000 字，每次请求就多花约 1000 token。

所以这里做三件事：**读取并合并多个记忆文件**、**注入时截断**、
**支持助手回写**（写操作有副作用，默认需要人工确认）。

写回只追加、不重写：记忆文件是人也会编辑的文本，重写会丢掉用户手写的内容。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from doudou.config.loader import Settings
from doudou.observability.logging import get_logger
from doudou.utils.text import truncate

logger = get_logger(__name__)

#: 注入系统提示词时的小标题。
MEMORY_SECTION_TITLE = "## 长期记忆"

#: 助手回写时的默认小节标题。
DEFAULT_SECTION = "## 助手记录"

#: 写回单条事实的长度上限。
MAX_FACT_CHARS = 2000

#: ``replace`` 匹配片段的最小长度，防止单字误删大面积记忆。
MIN_REPLACE_CHARS = 2

_HEADING_RE = re.compile(r"^#{1,6}\s+\S")
_DATE_SUFFIX_RE = re.compile(r"[（(]\d{4}-\d{2}-\d{2}[）)]$")


@dataclass(frozen=True, slots=True)
class MemoryRecordResult:
    """一次写入长期记忆的结果。"""

    written: str
    removed: tuple[str, ...] = ()
    deduped: bool = False
    unmatched_replace: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MemoryContent:
    """加载结果。"""

    text: str = ""
    files: list[Path] = field(default_factory=list)
    truncated: bool = False

    @property
    def empty(self) -> bool:
        return not self.text.strip()

    @property
    def chars(self) -> int:
        return len(self.text)


class MemoryStore:
    """记忆文件的读取与追加。

    可变对象，且带一个变更回调 —— 因为记忆是**在 Agent 构造时**注入提示词的，
    回写之后必须让 Agent 换掉提示词，否则用户会看到「它说记住了但下一轮还是不知道」。
    """

    def __init__(self, settings: Settings, *, max_chars: int | None = None) -> None:
        self.settings = settings
        self.max_chars = max_chars or settings.app.context.max_memory_chars
        self._paths = list(settings.memory_paths)
        self._on_change: Callable[[], Any] | None = None

    # ---------------------------------------------------------------- 查询

    @property
    def paths(self) -> list[Path]:
        return list(self._paths)

    @property
    def enabled(self) -> bool:
        """是否配置了记忆文件。没配置就没有记忆可读写。"""
        return bool(self._paths)

    @property
    def target(self) -> Path | None:
        """回写目标：第一个记忆文件（助手自己的那份，如 ``config/AGENTS.md``）。"""
        return self._paths[0] if self._paths else None

    # ---------------------------------------------------------------- 读取

    def load(self) -> MemoryContent:
        """读取并合并所有记忆文件。

        单个文件读失败只告警、不中断 —— 记忆是可选的上下文增强，
        不该因为它让整个服务起不来。
        """
        parts: list[str] = []
        used: list[Path] = []
        for path in self._paths:
            if not path.is_file():
                logger.debug("memory.file_missing", path=str(path))
                continue
            try:
                text = path.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError) as exc:
                logger.warning("memory.read_failed", path=str(path), error=str(exc))
                continue
            if text:
                parts.append(text)
                used.append(path)

        merged = "\n\n".join(parts)
        truncated = len(merged) > self.max_chars
        if truncated:
            logger.warning(
                "memory.truncated",
                chars=len(merged),
                limit=self.max_chars,
                hint="记忆每轮都会带进提示词，请精简",
            )
        return MemoryContent(
            text=truncate(merged, self.max_chars) if truncated else merged,
            files=used,
            truncated=truncated,
        )

    def render(self, content: MemoryContent | None = None) -> str:
        """渲染成提示词里的一节；没有记忆时返回空串。"""
        content = content if content is not None else self.load()
        if content.empty:
            return ""
        return f"{MEMORY_SECTION_TITLE}\n\n{content.text}"

    # ---------------------------------------------------------------- 写入

    def record(
        self,
        fact: str,
        *,
        replace: Sequence[str] = (),
        section: str = DEFAULT_SECTION,
    ) -> MemoryRecordResult:
        """写入一条事实，并按需淘汰同小节中指定的旧条目与完全重复条目。

        仅操作目标小节（默认 ``## 助手记录``）内的列表项（``- ...``），
        小节外用户手写的内容与其它标题段落原样保留。

        Args:
            fact: 要记录的新事实。
            replace: 可选的待淘汰旧条目原文或关键片段列表（长度至少 2 字）。
            section: 写入与淘汰的目标小节标题。

        Returns:
            包含写入文本、已淘汰旧条目与未命中提示的 :class:`MemoryRecordResult`。

        Raises:
            ValueError: 没有配置记忆文件、或事实为空。
        """
        target = self.target
        if target is None:
            raise ValueError(
                "没有配置记忆文件，无法记录。请先在 config.yaml 的 "
                "agent.memory_files 里指定一个文件（如 config/AGENTS.md）。"
            )
        cleaned = " ".join(fact.split())
        if not cleaned:
            raise ValueError("要记录的内容为空。")
        cleaned = truncate(cleaned, MAX_FACT_CHARS)
        stamp = datetime.now().strftime("%Y-%m-%d")

        existing = ""
        if target.is_file():
            try:
                existing = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise ValueError(f"读取记忆文件失败：{exc}") from exc

        entry = f"- {cleaned}（{stamp}）"
        new_text, removed, deduped, unmatched = _merge_memory_section(
            existing,
            entry=entry,
            cleaned_fact=cleaned,
            replace=replace,
            section=section.strip(),
        )

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(new_text, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise ValueError(f"写入记忆文件失败：{exc}") from exc

        logger.info(
            "memory.recorded",
            path=str(target),
            chars=len(cleaned),
            removed=len(removed),
            deduped=deduped,
            unmatched_replace=len(unmatched),
        )
        self.notify_changed()
        return MemoryRecordResult(
            written=cleaned,
            removed=tuple(removed),
            deduped=deduped,
            unmatched_replace=tuple(unmatched),
        )

    # ---------------------------------------------------------------- 变更通知

    def on_change(self, callback: Callable[[], Any]) -> None:
        """注册「记忆已变」的回调（由 factory 接到刷新提示词上）。

        回调的返回值被忽略 —— 它可能返回字符数（``refresh_memory``）或条数
        （``refresh_skills``），这里不关心。
        """
        self._on_change = callback

    def notify_changed(self) -> None:
        """触发回调；回调失败只告警 —— 文件已经写成功了，不该因此报错。"""
        if self._on_change is None:
            return
        try:
            self._on_change()
        except Exception as exc:
            logger.warning("memory.change_callback_failed", error=str(exc), exc_info=True)


def _strip_entry_wrapper(text: str) -> str:
    """剥离列表前缀（``- ``）与末尾日期标记（``（YYYY-MM-DD）``）。"""
    stripped = text.strip()
    if stripped.startswith("- "):
        stripped = stripped[2:].strip()
    elif stripped.startswith("* "):
        stripped = stripped[2:].strip()
    stripped = _DATE_SUFFIX_RE.sub("", stripped).strip()
    return stripped


def _normalize_key(text: str) -> str:
    """规范化条目文本以便去重与子串匹配。"""
    return " ".join(_strip_entry_wrapper(text).split()).casefold()


def _merge_memory_section(
    existing: str,
    *,
    entry: str,
    cleaned_fact: str,
    replace: Sequence[str],
    section: str,
) -> tuple[str, list[str], bool, list[str]]:
    """在目标小节内执行去重、淘汰旧条目并插入新条目，保留小节外全部手写内容。"""
    raw_needles = [item.strip() for item in replace if item and item.strip()]
    valid_needles: list[tuple[str, str]] = []
    too_short: list[str] = []
    for raw in raw_needles:
        norm = _normalize_key(raw)
        if len(norm) < MIN_REPLACE_CHARS:
            too_short.append(raw)
        else:
            valid_needles.append((raw, norm))

    lines = existing.splitlines()
    sec_start: int | None = None
    if section:
        for idx, line in enumerate(lines):
            if line.strip() == section:
                sec_start = idx
                break

    if sec_start is None:
        base = existing.rstrip("\n")
        if section:
            prefix = f"{base}\n\n{section}\n\n" if base else f"{section}\n\n"
        else:
            prefix = f"{base}\n" if base else ""
        return f"{prefix}{entry}\n", [], False, [*too_short, *(raw for raw, _ in valid_needles)]

    sec_end = len(lines)
    for idx in range(sec_start + 1, len(lines)):
        if _HEADING_RE.match(lines[idx].strip()):
            sec_end = idx
            break

    norm_fact = _normalize_key(cleaned_fact)
    removed: list[str] = []
    matched_raw: set[str] = set()
    deduped = False
    kept_section: list[str] = []

    for line in lines[sec_start + 1 : sec_end]:
        if line.lstrip().startswith("- "):
            norm_line = _normalize_key(line)
            matched_here = [raw for raw, norm in valid_needles if norm in norm_line]
            if matched_here:
                removed.append(line.strip())
                matched_raw.update(matched_here)
                continue
            if norm_line == norm_fact:
                deduped = True
                continue
        kept_section.append(line)

    # 插入到小节内最后一个非空行之后，保留与下一个标题间的空行分隔。
    insert_at = len(kept_section)
    while insert_at > 0 and not kept_section[insert_at - 1].strip():
        insert_at -= 1
    kept_section.insert(insert_at, entry)

    rebuilt = [*lines[: sec_start + 1], *kept_section, *lines[sec_end:]]
    unmatched = [*too_short, *(raw for raw, _ in valid_needles if raw not in matched_raw)]
    return "\n".join(rebuilt).rstrip("\n") + "\n", removed, deduped, unmatched


__all__ = [
    "DEFAULT_SECTION",
    "MAX_FACT_CHARS",
    "MEMORY_SECTION_TITLE",
    "MemoryContent",
    "MemoryRecordResult",
    "MemoryStore",
]
