"""轻量 ``.gitignore`` 解析与层级匹配器（纯 Python、零外部依赖）。

供 :mod:`doudou.tools.builtin.files` 的 ``workspace_list`` 与 ``workspace_search``
在 ``os.walk`` 剪枝阶段使用，使代码仓浏览自动遵守项目自身的忽略规则。

支持的 Git 规范：
- 注释（``#``）、空行、尾部未转义空格与反斜杠转义（``\\#``、``\\!``、``\\ ``）
- 取反规则（``!pattern``，按最后一条匹配规则生效）
- 仅目录规则（末尾 ``/``）
- 锚定规则（以 ``/`` 开头，或中间包含 ``/``）与任意深度名称匹配（不含 ``/``）
- ``*``、``?``、``[...]`` / ``[!...]``、``**/``、``/**``、``/**/``
- 嵌套子目录 ``.gitignore`` 继承（外层到内层，兄弟目录互不影响）及 ``.git/info/exclude``
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from doudou.observability.logging import get_logger

logger = get_logger(__name__)

#: 单个忽略文件的最大读取字节数（256 KiB），避免异常大文件拖慢遍历。
MAX_IGNORE_FILE_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class GitignoreRule:
    """单条已编译的 ``.gitignore`` 规则。"""

    #: 规则生效的基准目录（所属 ``.gitignore`` 所在目录，或仓库根）。
    base: Path
    #: 编译后的正则。``anchored=True`` 时匹配相对 ``base`` 的 POSIX 路径，否则匹配文件名。
    pattern: re.Pattern[str]
    #: 是否为 ``!`` 取反（重新包含）规则。
    negated: bool
    #: 是否仅匹配目录（原规则以 ``/`` 结尾）。
    dir_only: bool
    #: 是否锚定到 ``base``（原规则以 ``/`` 开头或去掉末尾 ``/`` 后仍包含 ``/``）。
    anchored: bool


def parse_gitignore_line(line: str, *, base: Path) -> GitignoreRule | None:
    """解析单行 ``.gitignore`` 规则；空行或注释返回 ``None``。"""
    text = _strip_unescaped_trailing_spaces(line.rstrip("\r\n"))
    if not text or text.startswith("#"):
        return None

    negated = False
    if text.startswith("!"):
        negated = True
        text = text[1:]
        if not text:
            return None

    dir_only = False
    if _has_unescaped_trailing_slash(text):
        dir_only = True
        while _has_unescaped_trailing_slash(text):
            text = text[:-1]
        if not text:
            return None

    anchored = False
    if text.startswith("/"):
        anchored = True
        text = text[1:]
        if not text:
            return None
    elif "/" in text:
        anchored = True

    compiled = _compile_gitignore_pattern(text)
    return GitignoreRule(
        base=base,
        pattern=compiled,
        negated=negated,
        dir_only=dir_only,
        anchored=anchored,
    )


def load_gitignore_file(file_path: Path, *, base: Path, root: Path) -> list[GitignoreRule]:
    """安全读取工作区内的 ``.gitignore`` / ``exclude`` 文件并返回规则列表。"""
    try:
        resolved = file_path.resolve()
        if not (resolved == root or resolved.is_relative_to(root)):
            return []
        if not resolved.is_file():
            return []
        if resolved.stat().st_size > MAX_IGNORE_FILE_BYTES:
            logger.warning("files.gitignore_too_large", path=str(resolved))
            return []
        content = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    rules: list[GitignoreRule] = []
    for raw_line in content.splitlines():
        rule = parse_gitignore_line(raw_line, base=base)
        if rule is not None:
            rules.append(rule)
    return rules


class GitignoreMatcher:
    """面向自顶向下 ``os.walk`` 的层级 ``.gitignore`` 匹配器。

    - 初始化时预加载 ``root`` 到 ``target`` 路径链上的所有祖先忽略规则；
    - 每次进入子目录时调用 :meth:`enter_dir` 增量继承当前目录的 ``.gitignore``；
    - 同一目录下无本地 ``.gitignore`` 时直接复用父目录规则列表，避免重复拷贝。
    """

    def __init__(self, *, root: Path, target: Path) -> None:
        self._root = root.resolve()
        self._target = target.resolve()
        self._effective: dict[Path, list[GitignoreRule]] = {}
        self._base_rules: list[GitignoreRule] = []
        self._preload_ancestors()

    def _preload_ancestors(self) -> None:
        chain: list[Path] = []
        current = self._target
        while True:
            chain.append(current)
            if current == self._root or current.parent == current:
                break
            current = current.parent
        chain.reverse()

        accumulated: list[GitignoreRule] = []
        for directory in chain:
            local = self._load_dir_rules(directory)
            if local:
                accumulated = [*accumulated, *local]
            self._effective[directory] = accumulated
        self._base_rules = accumulated

    def _load_dir_rules(self, directory: Path) -> list[GitignoreRule]:
        rules: list[GitignoreRule] = []
        # 仓库根的 .git/info/exclude 优先级低于同目录 .gitignore，先加载。
        exclude = directory / ".git" / "info" / "exclude"
        rules.extend(load_gitignore_file(exclude, base=directory, root=self._root))
        gitignore = directory / ".gitignore"
        rules.extend(load_gitignore_file(gitignore, base=directory, root=self._root))
        return rules

    def enter_dir(self, directory: Path) -> None:
        """进入目录时加载其局部忽略规则（幂等）。"""
        resolved = directory.resolve()
        if resolved in self._effective:
            return
        parent_rules = self._effective.get(resolved.parent, self._base_rules)
        local = self._load_dir_rules(resolved)
        self._effective[resolved] = [*parent_rules, *local] if local else parent_rules

    def is_ignored(self, path: Path, *, is_dir: bool) -> bool:
        """判定工作区内的文件或目录是否被 ``.gitignore`` 忽略（最后一条匹配规则生效）。"""
        parent = path.parent.resolve()
        rules = self._effective.get(parent, self._base_rules)
        if not rules:
            return False

        ignored = False
        name = path.name
        for rule in rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.anchored:
                try:
                    rel = path.relative_to(rule.base).as_posix()
                except ValueError:
                    continue
                matched = rule.pattern.match(rel) is not None
            else:
                matched = rule.pattern.match(name) is not None
            if matched:
                ignored = not rule.negated
        return ignored


def _strip_unescaped_trailing_spaces(text: str) -> str:
    """去掉行尾未用反斜杠转义的空格。"""
    end = len(text)
    while end > 0 and text[end - 1] == " ":
        slashes = 0
        pos = end - 2
        while pos >= 0 and text[pos] == "\\":
            slashes += 1
            pos -= 1
        if slashes % 2 == 1:
            break
        end -= 1
    return text[:end]


def _has_unescaped_trailing_slash(text: str) -> bool:
    if not text.endswith("/"):
        return False
    slashes = 0
    pos = len(text) - 2
    while pos >= 0 and text[pos] == "\\":
        slashes += 1
        pos -= 1
    return slashes % 2 == 0


def _compile_gitignore_pattern(pattern: str) -> re.Pattern[str]:
    """把单条 gitignore glob 翻译为正则。"""
    out: list[str] = ["^"]
    index = 0
    length = len(pattern)

    while index < length:
        if pattern.startswith("**/", index):
            # 匹配零个或多个目录层级
            out.append("(?:.*/)?")
            index += 3
            continue
        if pattern.startswith("/**", index) and index + 3 == length:
            # 匹配目录内的所有内容（不匹配目录自身，便于后续 ! 规则生效）
            out.append("/.*")
            index += 3
            continue
        if pattern.startswith("/**/", index):
            out.append("/(?:.*/)?")
            index += 4
            continue
        if pattern.startswith("**", index):
            out.append(".*")
            index += 2
            continue

        char = pattern[index]
        if char == "\\":
            if index + 1 < length:
                out.append(re.escape(pattern[index + 1]))
                index += 2
            else:
                out.append(re.escape("\\"))
                index += 1
        elif char == "*":
            out.append("[^/]*")
            index += 1
        elif char == "?":
            out.append("[^/]")
            index += 1
        elif char == "[":
            parsed, next_index = _consume_char_class(pattern, index)
            out.append(parsed)
            index = next_index
        else:
            out.append(re.escape(char))
            index += 1

    out.append("$")
    return re.compile("".join(out))


def _consume_char_class(pattern: str, start: int) -> tuple[str, int]:
    """解析 ``[...]`` 字符集；未闭合时退化为字面量 ``[``。"""
    length = len(pattern)
    index = start + 1
    negate = False
    if index < length and pattern[index] in ("!", "^"):
        negate = True
        index += 1

    body: list[str] = []
    if index < length and pattern[index] == "]":
        body.append(r"\]")
        index += 1

    while index < length:
        char = pattern[index]
        if char == "]":
            if not body:
                return re.escape("["), start + 1
            prefix = "[^" if negate else "["
            return prefix + "".join(body) + "]", index + 1
        if char == "\\" and index + 1 < length:
            body.append(re.escape(pattern[index + 1]))
            index += 2
            continue
        if char == "/":
            # gitignore 字符集不跨路径分隔符
            index += 1
            continue
        body.append(char)
        index += 1

    return re.escape("["), start + 1


__all__ = ["GitignoreMatcher", "GitignoreRule", "load_gitignore_file", "parse_gitignore_line"]
