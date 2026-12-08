"""Local file helpers that are not part of the virtual filesystem.

读写一体的工作区文件工具。两道防线叠在一起：

1. **硬边界**（本模块）—— 所有路径 ``resolve()`` 之后必须落在工作区内。
   只检查字符串里有没有 ``..`` 是挡不住软链接的；
2. **细粒度规则**（``agent.permissions``）—— 在硬边界之上再限制具体路径，
   例如「工作区里都能写，但 ``.env`` 和 ``secrets/`` 一律拒绝」。

写类工具还声明了 ``side_effects=True``，因此默认每次调用都要人工确认。
三层各管一件事：**确认**决定「要不要做」，**权限**决定「能不能碰这个路径」，
**硬边界**保证「跑不出工作区」。

工具名用 ``workspace_*`` 前缀：前缀本身说明了「操作的边界是工作区」，
也避免日后接入任何工具时撞名 —— ``tools.registry`` 对重名是「留前者、丢后者」，
那种静默失效比报错更难查。
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterator, Sequence
from pathlib import Path

from langchain_core.tools import BaseTool, tool

from doudou.agent.permissions import PermissionPolicy, relative_workspace_path
from doudou.config.loader import Settings
from doudou.observability.logging import get_logger
from doudou.tools.builtin.gitignore import GitignoreMatcher
from doudou.tools.decorators import annotate
from doudou.utils.text import truncate

logger = get_logger(__name__)

GROUP = "files"

#: 拒绝读取超过「单次上限 × 这个倍数」的文件。
#: 否则一次误读一个 GB 级文件就会把内存吃光（截断发生在读完之后）。
SIZE_GUARD_FACTOR = 8

#: 列目录与搜索时默认跳过的噪音目录（版本库元数据、虚拟环境、依赖与构建缓存）。
#: 注意不包含 ``.offload``，确保上下文卸载文件仍可按需查看。
DEFAULT_IGNORE_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".idea",
        ".vscode",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
        "coverage",
        "htmlcov",
    }
)

#: ``workspace_search`` 跳过的单文件字节上限（1 MiB），避免扫描超大生成物或日志。
SEARCH_MAX_FILE_BYTES = 1_000_000
#: ``workspace_search`` 单行预览字符上限，避免压缩后的单行文件撑爆上下文。
SEARCH_MAX_LINE_CHARS = 240
#: ``workspace_search`` 允许返回的最大匹配条数上限。
SEARCH_MAX_RESULTS_CAP = 200


class FilesError(ValueError):
    """文件访问失败。消息会直接回填给模型。"""


def build_tools(settings: Settings) -> Sequence[BaseTool]:
    """构造文件工具。

    读/列/搜工具始终可用且免人工确认；**写/改/删**同样注册，但声明了
    ``side_effects=True``，因此在默认策略下每次调用都要人工确认，并且还要过
    ``agent.permissions`` 的路径规则。两层叠加：确认解决「要不要做」，
    权限解决「能不能碰这个路径」。
    """
    config = settings.app.tools.files
    root = settings.root_dir.resolve()
    policy = PermissionPolicy(settings.app)

    @tool
    def workspace_read(
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """读取工作区里的文本文件（支持按行号分段读取）。

        Args:
            path: 相对工作区的路径（如 ``report.md``、``src/app.py``），
                也接受落在工作区内的绝对路径。
            start_line: 可选起始行号（从 1 开始，含该行）。
            end_line: 可选结束行号（含该行）；配合 ``start_line`` 分段读大文件。

        Returns:
            带行号（``行号| 内容``）的文件内容（超长会截断）；
            文件不存在时给出工作区里有哪些文件。

        只读免人工确认；读工作区代码与文档一律优先使用本工具（不要用 shell_exec 读文件）。
        行号前缀仅供定位参考，不属于文件原文，调用 ``workspace_edit`` 时不要带行号。
        """
        if start_line is not None and start_line < 1:
            raise FilesError("start_line 必须 >= 1。")
        if end_line is not None and end_line < 1:
            raise FilesError("end_line 必须 >= 1。")
        if start_line is not None and end_line is not None and end_line < start_line:
            raise FilesError("end_line 不能小于 start_line。")

        target = _resolve(root, path)
        policy.require_target("read", target, root=root)
        if not target.is_file():
            raise FilesError(
                f"工作区里没有文件 {path!r}。现有文件："
                f"{_preview_files(root, config.max_list, policy=policy)}"
            )

        size = target.stat().st_size
        guard = config.max_read_chars * SIZE_GUARD_FACTOR
        if size > guard:
            raise FilesError(
                f"文件 {path!r} 有 {size} 字节，超过单次读取上限，已拒绝加载。"
                "请用其它方式处理（例如先拆分）。"
            )
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise FilesError(f"文件 {path!r} 不是 UTF-8 文本，无法读取。") from exc
        except OSError as exc:
            raise FilesError(f"读取 {path!r} 失败：{exc}") from exc

        rel = _relative(root, target)
        lines = text.splitlines()
        total_lines = len(lines)
        logger.info(
            "tools.workspace_read",
            path=rel,
            bytes=size,
            start_line=start_line,
            end_line=end_line,
        )
        if not lines:
            return ""

        if start_line is not None or end_line is not None:
            start = start_line or 1
            end = min(end_line or total_lines, total_lines)
            if start > total_lines:
                return f"文件 {rel} 只有 {total_lines} 行，请求起始行 {start} 超出范围。"
            header = f"# {rel}（第 {start}-{end} 行 / 共 {total_lines} 行）"
            numbered = [
                f"{lineno}| {line}" for lineno, line in enumerate(lines[start - 1 : end], start)
            ]
        else:
            header = f"# {rel}（共 {total_lines} 行）"
            numbered = [f"{lineno}| {line}" for lineno, line in enumerate(lines, 1)]

        return truncate(header + "\n" + "\n".join(numbered), config.max_read_chars)

    @tool
    def workspace_list(
        directory: str = "",
        max_depth: int | None = None,
        glob: str = "",
    ) -> str:
        """列出工作区目录与文件（自动遵守 .gitignore）。

        Args:
            directory: 相对工作区的子目录；留空表示工作区根目录。
            max_depth: 可选最大目录深度（从 1 开始，如 ``1`` 只看当前层，``2`` 看两层）；
                留空表示递归列出全部层级。分析代码仓时建议先用 ``max_depth=2`` 看整体结构。
            glob: 可选文件名或相对路径通配符（如 ``*.py``、``tests/*``），用于按模式筛文件。

        Returns:
            按路径排序的文件与子目录清单；目录为空或无匹配时说明情况。

        只读免人工确认，自动遵守 ``.gitignore`` 并跳过 ``.git``、``.venv``、
        ``node_modules`` 等噪音目录。
        """
        if max_depth is not None and max_depth < 1:
            raise FilesError("max_depth 必须 >= 1。")

        target = _resolve(root, directory) if directory.strip() else root
        policy.require_target("read", target, root=root)
        if not target.is_dir():
            raise FilesError(f"工作区里没有目录 {directory!r}。")

        pattern = glob.strip()
        files, dirs = _collect_entries(
            root=root,
            target=target,
            policy=policy,
            max_depth=max_depth,
            pattern=pattern,
        )
        logger.info(
            "tools.workspace_list",
            directory=_relative(root, target),
            max_depth=max_depth,
            glob=pattern or None,
            files=len(files),
            dirs=len(dirs),
        )

        if not files and not dirs:
            if pattern:
                return f"目录 {_relative(root, target)} 下没有匹配 {pattern!r} 的文件。"
            shown = target.relative_to(root)
            where = "工作区根目录" if str(shown) == "." else f"目录 {shown.as_posix()}"
            return f"{where}还没有任何文件。"

        lines: list[str] = []
        if dirs:
            lines.append(f"子目录（共 {len(dirs)} 个，按路径排序）：")
            for item in dirs[: config.max_list]:
                lines.append(f"- {item.relative_to(root).as_posix()}/")
            if len(dirs) > config.max_list:
                lines.append(f"（子目录仅显示前 {config.max_list} 个）")

        if files:
            lines.append(f"共 {len(files)} 个文件（按路径排序）：")
            for item in files[: config.max_list]:
                lines.append(f"- {item.relative_to(root).as_posix()}（{item.stat().st_size} 字节）")
            if len(files) > config.max_list:
                lines.append(
                    f"（仅显示前 {config.max_list} 个，可用 directory/max_depth/glob 缩小范围）"
                )

        return "\n".join(lines)

    @tool
    def workspace_search(
        query: str,
        directory: str = "",
        glob: str = "",
        regex: bool = False,
        case_sensitive: bool = False,
        max_results: int = 50,
    ) -> str:
        """在工作区文本文件中搜索关键字或正则（自动过滤噪音）。

        Args:
            query: 要搜索的关键字或正则表达式。
            directory: 可选相对工作区的子目录，缩小搜索范围；留空表示搜索整个工作区。
            glob: 可选文件名或相对路径通配符（如 ``*.py``、``src/**/*.ts``）。
            regex: 是否把 ``query`` 当作正则表达式；默认 ``False``（按字面文本匹配）。
            case_sensitive: 是否区分大小写；默认 ``False``。
            max_results: 最多返回的匹配行数（默认 50，上限 200）。

        Returns:
            ``相对路径:行号: 匹配行内容`` 格式的结果清单，可直接配合
            ``workspace_read(path, start_line=..., end_line=...)`` 查看上下文。

        只读免人工确认，自动遵守 ``.gitignore`` 并跳过常见噪音目录、二进制与超大文件。
        在工作区代码仓里查找符号定义、配置项或文本时优先用本工具，
        不要用 shell_exec 跑 grep/findstr。
        """
        if not query.strip():
            raise FilesError("搜索关键词不能为空。")

        target = _resolve(root, directory) if directory.strip() else root
        policy.require_target("read", target, root=root)
        if not target.is_dir():
            raise FilesError(f"工作区里没有目录 {directory!r}。")

        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            compiled = re.compile(query if regex else re.escape(query), flags)
        except re.error as exc:
            raise FilesError(f"正则表达式无效：{exc}") from exc

        limit = max(1, min(max_results, SEARCH_MAX_RESULTS_CAP))
        pattern = glob.strip()
        matches: list[str] = []
        matched_files: set[str] = set()
        truncated = False

        for file_path in _iter_workspace_files(
            root=root,
            target=target,
            policy=policy,
            pattern=pattern,
        ):
            try:
                if file_path.stat().st_size > SEARCH_MAX_FILE_BYTES:
                    continue
                raw = file_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue

            rel = file_path.relative_to(root).as_posix()
            for lineno, line in enumerate(text.splitlines(), 1):
                if compiled.search(line) is None:
                    continue
                if len(matches) >= limit:
                    truncated = True
                    break
                matched_files.add(rel)
                snippet = truncate(line.strip(), SEARCH_MAX_LINE_CHARS)
                matches.append(f"{rel}:{lineno}: {snippet}")
            if truncated:
                break

        logger.info(
            "tools.workspace_search",
            query=truncate(query, 100),
            directory=_relative(root, target),
            glob=pattern or None,
            regex=regex,
            matches=len(matches),
            files=len(matched_files),
            truncated=truncated,
        )

        if not matches:
            return f"未在工作区找到匹配 {query!r} 的内容。"

        suffix = f"，已达上限 {limit} 条，请缩小 directory 或 glob" if truncated else ""
        header = f"找到 {len(matches)} 处匹配（涉及 {len(matched_files)} 个文件{suffix}）："
        return truncate(header + "\n" + "\n".join(matches), config.max_read_chars)

    @tool
    def workspace_write(path: str, content: str) -> str:
        """把内容写入工作区里的文件（新建或整体覆盖）。

        Args:
            path: 相对工作区的路径，例如 ``report.md``。
            content: 完整文件内容。**会覆盖原有内容**。

        Returns:
            写入结果与字节数。

        需要「改」已有文件的一小部分时，用 workspace_edit 而不是整体覆盖 ——
        覆盖会丢掉你没看到的那部分。写之前若不确定现有内容，先 workspace_read。
        """
        target = _resolve(root, path)
        policy.require_target("write", target, root=root)
        if target.exists() and target.is_dir():
            raise FilesError(f"{path!r} 是一个目录，不能用 workspace_write 覆盖。")
        if len(content) > config.max_write_chars:
            raise FilesError(
                f"内容有 {len(content)} 字，超过单次写入上限"
                f"（{config.max_write_chars} 字）。请拆分后分次写入。"
            )
        existed = target.exists()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise FilesError(f"写入 {path!r} 失败：{exc}") from exc
        size = target.stat().st_size
        logger.info("tools.workspace_write", path=_relative(root, target), bytes=size)
        action = "已覆盖" if existed else "已创建"
        return f"{action} {path}（{size} 字节）。"

    @tool
    def workspace_edit(path: str, old: str, new: str) -> str:
        """在文件里做一次精确字符串替换。

        Args:
            path: 相对工作区的路径。
            old: 要被替换的原文，必须**在文件里唯一出现**。
            new: 替换成的内容。

        Returns:
            替换结果。

        用于改动已有文件的一小部分。``old`` 出现多次时会拒绝执行 ——
        那说明它不够具体，硬替换会改到不该改的地方。
        """
        target = _resolve(root, path)
        policy.require_target("write", target, root=root)
        if not target.is_file():
            raise FilesError(f"工作区里没有文件 {path!r}。")
        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise FilesError(f"读取 {path!r} 失败：{exc}") from exc

        occurrences = text.count(old)
        if occurrences == 0:
            raise FilesError(f"在 {path!r} 里找不到要替换的原文，请先 workspace_read 确认。")
        if occurrences > 1:
            raise FilesError(
                f"要替换的原文在 {path!r} 里出现了 {occurrences} 次，无法确定改哪一处。"
                "请给出更长、更唯一的上下文。"
            )
        updated = text.replace(old, new, 1)
        if len(updated) > config.max_write_chars:
            raise FilesError(f"替换后超过单次写入上限（{config.max_write_chars} 字）。")
        try:
            target.write_text(updated, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise FilesError(f"写入 {path!r} 失败：{exc}") from exc
        logger.info("tools.workspace_edit", path=_relative(root, target))
        return f"已修改 {path}（替换 1 处）。"

    @tool
    def workspace_delete(path: str) -> str:
        """删除工作区里的一个文件或空目录。

        Args:
            path: 相对工作区的路径。

        Returns:
            删除结果。

        这是不可逆操作。只在用户明确要求删除时使用；不确定就先问。
        非空目录不会被删除（避免一次删掉一堆东西）。
        """
        target = _resolve(root, path)
        policy.require_target("write", target, root=root)
        if target == root:
            raise FilesError("不能删除工作区根目录。")
        if not target.exists():
            raise FilesError(f"工作区里没有 {path!r}。")
        try:
            if target.is_dir():
                if any(target.iterdir()):
                    raise FilesError(f"目录 {path!r} 非空，请先逐个删除其中文件。")
                target.rmdir()
            else:
                target.unlink()
        except OSError as exc:
            raise FilesError(f"删除 {path!r} 失败：{exc}") from exc
        logger.info("tools.workspace_delete", path=_relative(root, target))
        return f"已删除 {path}。"

    annotate(workspace_read, group=GROUP, side_effects=False)
    annotate(workspace_list, group=GROUP, side_effects=False)
    annotate(workspace_search, group=GROUP, side_effects=False)
    # 写类：有副作用 → 默认需要人工确认；且都会过 policy.require("write", ...)
    annotate(workspace_write, group=GROUP, side_effects=True)
    annotate(workspace_edit, group=GROUP, side_effects=True)
    annotate(workspace_delete, group=GROUP, side_effects=True)
    return [
        workspace_read,
        workspace_list,
        workspace_search,
        workspace_write,
        workspace_edit,
        workspace_delete,
    ]


def _resolve(root: Path, path: str) -> Path:
    """拼出绝对路径并确认它仍在工作区内。

    先 ``resolve()`` 再比较，因此软链接与 ``..`` 都会被展开后拦下。
    若传入的绝对路径本身就落在工作区内，允许直接访问；落在工作区外则拒绝。
    """
    if not path.strip():
        raise FilesError("路径不能为空。")
    root_resolved = root.resolve()
    raw = path.strip()
    candidate = Path(raw.replace("\\", "/"))
    if candidate.is_absolute():
        resolved = candidate.resolve()
        if resolved == root_resolved or resolved.is_relative_to(root_resolved):
            return resolved
        raise FilesError(f"路径 {path!r} 落在工作区之外，请给相对工作区的路径。")
    resolved = (root_resolved / candidate).resolve()
    if resolved != root_resolved and not resolved.is_relative_to(root_resolved):
        raise FilesError(f"路径 {path!r} 指向工作区之外，已拒绝访问。")
    return resolved


def _is_readable(root: Path, candidate: Path, policy: PermissionPolicy) -> bool:
    """检查目标是否在工作区内且未被权限规则拒绝读。"""
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    if resolved != root and not resolved.is_relative_to(root):
        return False
    return policy.check("read", relative_workspace_path(root, resolved)).allowed


def _matches_glob(root: Path, target: Path, path: Path, pattern: str) -> bool:
    """同时匹配文件名、相对目标目录路径与相对工作区路径，兼容常见 glob 写法。"""
    if not pattern:
        return True
    rel_root = path.relative_to(root).as_posix()
    rel_target = path.relative_to(target).as_posix()
    return (
        fnmatch.fnmatch(path.name, pattern)
        or fnmatch.fnmatch(rel_target, pattern)
        or fnmatch.fnmatch(rel_root, pattern)
    )


def _collect_entries(
    *,
    root: Path,
    target: Path,
    policy: PermissionPolicy,
    max_depth: int | None,
    pattern: str,
) -> tuple[list[Path], list[Path]]:
    """遍历目录并返回排序后的 ``(files, dirs)``。

    - 始终剪枝 ``DEFAULT_IGNORE_DIRS``、逃逸工作区的软链接以及权限规则拒绝的目录；
    - ``max_depth`` 为空时不单独返回子目录（避免噪音）；指定 ``max_depth`` 时，
      达到深度边界仍保留子目录清单，方便模型看清代码仓目录结构。
    """
    files: list[Path] = []
    dirs: list[Path] = []
    gitignore = GitignoreMatcher(root=root, target=target)

    for dirpath, dirnames, filenames in os.walk(target):
        current = Path(dirpath)
        gitignore.enter_dir(current)
        rel_parts = current.relative_to(target).parts
        depth = len(rel_parts)

        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            if name in DEFAULT_IGNORE_DIRS:
                continue
            sub = current / name
            if not _is_readable(root, sub, policy):
                continue
            if gitignore.is_ignored(sub, is_dir=True):
                continue
            if max_depth is not None and depth + 1 >= max_depth:
                # 到达深度上限：不再向下递归，若未指定文件 glob 则展示该子目录
                if not pattern:
                    dirs.append(sub)
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            item = current / name
            if not item.is_file():
                continue
            if not _is_readable(root, item, policy):
                continue
            if gitignore.is_ignored(item, is_dir=False):
                continue
            if not _matches_glob(root, target, item, pattern):
                continue
            files.append(item)

    files.sort(key=lambda item: item.relative_to(root).as_posix())
    dirs.sort(key=lambda item: item.relative_to(root).as_posix())
    return files, dirs


def _iter_workspace_files(
    *,
    root: Path,
    target: Path,
    policy: PermissionPolicy,
    pattern: str,
) -> Iterator[Path]:
    """按路径字典序流式产出工作区内可读文件，供搜索与预览复用。"""
    gitignore = GitignoreMatcher(root=root, target=target)
    for dirpath, dirnames, filenames in os.walk(target):
        current = Path(dirpath)
        gitignore.enter_dir(current)
        dirnames[:] = [
            name
            for name in sorted(dirnames)
            if name not in DEFAULT_IGNORE_DIRS
            and _is_readable(root, current / name, policy)
            and not gitignore.is_ignored(current / name, is_dir=True)
        ]
        for name in sorted(filenames):
            item = current / name
            if not item.is_file():
                continue
            if not _is_readable(root, item, policy):
                continue
            if gitignore.is_ignored(item, is_dir=False):
                continue
            if not _matches_glob(root, target, item, pattern):
                continue
            yield item


def _preview_files(root: Path, limit: int, *, policy: PermissionPolicy) -> str:
    if not root.is_dir():
        return "（工作区目录还不存在）"
    names: list[str] = []
    for item in _iter_workspace_files(root=root, target=root, policy=policy, pattern=""):
        names.append(item.relative_to(root).as_posix())
        if len(names) >= limit:
            break
    return "、".join(names) if names else "（工作区为空）"


def _relative(root: Path, target: Path) -> str:
    """日志里用相对路径，避免把机器的绝对路径写进日志。"""
    try:
        return target.relative_to(root).as_posix()
    except ValueError:
        return str(target)


__all__ = ["DEFAULT_IGNORE_DIRS", "GROUP", "FilesError", "build_tools"]
