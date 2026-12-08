"""files：只读工作区访问与路径逃逸防护。"""

from __future__ import annotations

import pytest

from doudou.config.loader import Settings
from doudou.tools.builtin.files import FilesError, build_tools


def tools_by_name(settings: Settings) -> dict[str, object]:
    return {item.name: item for item in build_tools(settings)}


@pytest.fixture
def workspace(tools_settings) -> object:  # type: ignore[no-untyped-def]
    """准备好工作区目录与其外的「敏感文件」，用于验证逃逸防护。"""
    settings = tools_settings()
    root = settings.root_dir
    root.mkdir(parents=True, exist_ok=True)
    (root / "report.md").write_text("# 报告\n\n内容", encoding="utf-8")
    (root / "sub").mkdir(exist_ok=True)
    (root / "sub" / "note.txt").write_text("嵌套文件", encoding="utf-8")
    return settings


def test_read_file(workspace) -> None:  # type: ignore[no-untyped-def]
    tools = tools_by_name(workspace)

    assert "内容" in tools["workspace_read"].invoke({"path": "report.md"})


def test_read_nested_file(workspace) -> None:  # type: ignore[no-untyped-def]
    tools = tools_by_name(workspace)

    assert "嵌套文件" in tools["workspace_read"].invoke({"path": "sub/note.txt"})


def test_list_files(workspace) -> None:  # type: ignore[no-untyped-def]
    tools = tools_by_name(workspace)

    listed = tools["workspace_list"].invoke({})

    assert "report.md" in listed
    assert "sub/note.txt" in listed
    assert "共 2 个文件" in listed


def test_list_subdirectory(workspace) -> None:  # type: ignore[no-untyped-def]
    tools = tools_by_name(workspace)

    assert "sub/note.txt" in tools["workspace_list"].invoke({"directory": "sub"})


def test_list_empty_workspace(tools_settings) -> None:  # type: ignore[no-untyped-def]
    settings = tools_settings()
    settings.root_dir.mkdir(parents=True, exist_ok=True)

    assert "还没有任何文件" in tools_by_name(settings)["workspace_list"].invoke({})


def test_read_missing_file_lists_alternatives(workspace) -> None:  # type: ignore[no-untyped-def]
    tools = tools_by_name(workspace)

    with pytest.raises(FilesError, match="report"):
        tools["workspace_read"].invoke({"path": "nope.md"})


# --------------------------------------------------------------------------- 路径防护


@pytest.mark.parametrize(
    "path",
    ["../outside.txt", "sub/../../outside.txt", "..", "./../x"],
)
def test_traversal_is_rejected(workspace, path: str) -> None:  # type: ignore[no-untyped-def]
    tools = tools_by_name(workspace)

    with pytest.raises(FilesError, match="工作区之外"):
        tools["workspace_read"].invoke({"path": path})


def test_absolute_path_is_rejected(workspace) -> None:  # type: ignore[no-untyped-def]
    tools = tools_by_name(workspace)

    with pytest.raises(FilesError, match="相对工作区"):
        tools["workspace_read"].invoke({"path": "C:/Windows/win.ini"})


def test_empty_path_is_rejected(workspace) -> None:  # type: ignore[no-untyped-def]
    tools = tools_by_name(workspace)

    with pytest.raises(FilesError, match="路径不能为空"):
        tools["workspace_read"].invoke({"path": "  "})


def test_symlink_escape_is_rejected(workspace, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """字符串里没有 ``..`` 也可能跑出去 —— 靠 resolve() 之后比较才拦得住。"""
    root = workspace.root_dir
    outside = tmp_path / "outside.txt"
    outside.write_text("工作区外的内容", encoding="utf-8")
    link = root / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持创建符号链接")

    with pytest.raises(FilesError, match="工作区之外"):
        tools_by_name(workspace)["workspace_read"].invoke({"path": "link.txt"})


def test_large_file_is_refused_before_reading(workspace) -> None:  # type: ignore[no-untyped-def]
    """超大文件在读之前就被挡掉，避免一次性把内存吃光。"""
    root = workspace.root_dir
    limit = workspace.app.tools.files.max_read_chars
    (root / "huge.txt").write_text("x" * (limit * 20), encoding="utf-8")

    with pytest.raises(FilesError, match="超过单次读取上限"):
        tools_by_name(workspace)["workspace_read"].invoke({"path": "huge.txt"})


def test_read_truncates_within_limit(workspace) -> None:  # type: ignore[no-untyped-def]
    root = workspace.root_dir
    limit = workspace.app.tools.files.max_read_chars
    (root / "big.txt").write_text("y" * (limit + 1000), encoding="utf-8")

    text = tools_by_name(workspace)["workspace_read"].invoke({"path": "big.txt"})

    assert "已截断" in text


def test_non_utf8_file_is_reported(workspace) -> None:  # type: ignore[no-untyped-def]
    (workspace.root_dir / "binary.bin").write_bytes(b"\xff\xfe\x00\x01")

    with pytest.raises(FilesError, match="不是 UTF-8"):
        tools_by_name(workspace)["workspace_read"].invoke({"path": "binary.bin"})


def test_list_missing_directory(workspace) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(FilesError, match="没有目录"):
        tools_by_name(workspace)["workspace_list"].invoke({"directory": "nope"})


def test_files_error_is_a_value_error() -> None:
    assert issubclass(FilesError, ValueError)


# --------------------------------------------------------------------------- 行号分段读与工作区内绝对路径


def test_read_supports_line_range_and_numbers(workspace) -> None:  # type: ignore[no-untyped-def]
    root = workspace.root_dir
    (root / "code.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
    tools = tools_by_name(workspace)

    sliced = tools["workspace_read"].invoke({"path": "code.py", "start_line": 2, "end_line": 3})

    assert "第 2-3 行 / 共 4 行" in sliced
    assert "2| line2" in sliced
    assert "3| line3" in sliced
    assert "1| line1" not in sliced
    assert "4| line4" not in sliced


def test_read_out_of_range_and_invalid_line_args(workspace) -> None:  # type: ignore[no-untyped-def]
    tools = tools_by_name(workspace)

    out_of_range = tools["workspace_read"].invoke({"path": "report.md", "start_line": 99})
    assert "超出范围" in out_of_range

    with pytest.raises(FilesError, match="start_line"):
        tools["workspace_read"].invoke({"path": "report.md", "start_line": 0})
    with pytest.raises(FilesError, match="end_line 不能小于 start_line"):
        tools["workspace_read"].invoke({"path": "report.md", "start_line": 3, "end_line": 2})


def test_absolute_path_inside_workspace_is_accepted(workspace) -> None:  # type: ignore[no-untyped-def]
    """代码仓就在工作区内时，传入工作区内的绝对路径应当被接受，不再拒收。"""
    target = workspace.root_dir / "report.md"
    tools = tools_by_name(workspace)

    content = tools["workspace_read"].invoke({"path": str(target)})

    assert "内容" in content


# --------------------------------------------------------------------------- 目录过滤、深度与 glob


def test_list_ignores_repo_noise_dirs(workspace) -> None:  # type: ignore[no-untyped-def]
    root = workspace.root_dir
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main", encoding="utf-8")
    (root / ".venv" / "lib").mkdir(parents=True)
    (root / ".venv" / "lib" / "pkg.py").write_text("x = 1", encoding="utf-8")
    (root / "node_modules" / "dep").mkdir(parents=True)
    (root / "node_modules" / "dep" / "index.js").write_text("1", encoding="utf-8")
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "a.pyc").write_bytes(b"\x00\x01")
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("print('ok')", encoding="utf-8")

    listed = tools_by_name(workspace)["workspace_list"].invoke({})

    assert "src/main.py" in listed
    assert ".git" not in listed
    assert ".venv" not in listed
    assert "node_modules" not in listed
    assert "__pycache__" not in listed


def test_list_supports_max_depth_and_glob(workspace) -> None:  # type: ignore[no-untyped-def]
    root = workspace.root_dir
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "app.py").write_text("a = 1", encoding="utf-8")
    (root / "src" / "pkg" / "deep.py").write_text("b = 2", encoding="utf-8")
    tools = tools_by_name(workspace)

    depth1 = tools["workspace_list"].invoke({"max_depth": 1})
    assert "report.md" in depth1
    assert "src/" in depth1
    assert "sub/" in depth1
    assert "src/app.py" not in depth1

    only_py = tools["workspace_list"].invoke({"glob": "*.py"})
    assert "src/app.py" in only_py
    assert "src/pkg/deep.py" in only_py
    assert "report.md" not in only_py


# --------------------------------------------------------------------------- 代码搜索


def test_search_literal_regex_and_filters(workspace) -> None:  # type: ignore[no-untyped-def]
    root = workspace.root_dir
    (root / "src").mkdir()
    (root / "src" / "alpha.py").write_text(
        "def handle_request():\n    return 42\n", encoding="utf-8"
    )
    (root / "src" / "beta.md").write_text("handle_request 文档\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("handle_request\n", encoding="utf-8")
    (root / "bin.dat").write_bytes(b"\x00handle_request\x00")
    tools = tools_by_name(workspace)

    res = tools["workspace_search"].invoke({"query": "handle_request", "glob": "*.py"})
    assert "src/alpha.py:1: def handle_request():" in res
    assert "beta.md" not in res
    assert ".git" not in res
    assert "bin.dat" not in res

    regex_res = tools["workspace_search"].invoke({"query": r"return\s+\d+", "regex": True})
    assert "src/alpha.py:2: return 42" in regex_res

    with pytest.raises(FilesError, match="正则表达式无效"):
        tools["workspace_search"].invoke({"query": "[unclosed", "regex": True})


def test_search_respects_permission_policy(settings_factory, tmp_path) -> None:  # type: ignore[no-untyped-def]
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".env").write_text("SECRET_TOKEN=topsecret\n", encoding="utf-8")
    (ws / "app.py").write_text("TOKEN_NAME = 'public'\n", encoding="utf-8")
    settings = settings_factory(
        config_yaml=(
            "filesystem:\n"
            f'  root_dir: "{ws.as_posix()}"\n'
            "agent:\n"
            "  permissions:\n"
            "    - operations: [read]\n"
            '      paths: ["/**/.env"]\n'
            "      mode: deny\n"
        )
    )
    tools = tools_by_name(settings)

    res = tools["workspace_search"].invoke({"query": "TOKEN"})
    assert "app.py:1:" in res
    assert ".env" not in res
    assert "topsecret" not in res

    listed = tools["workspace_list"].invoke({})
    assert "app.py" in listed
    assert ".env" not in listed


# --------------------------------------------------------------------------- .gitignore 支持


def test_list_and_search_respect_gitignore_rules(workspace) -> None:  # type: ignore[no-untyped-def]
    """遵守 .gitignore 的通配、目录规则、锚定、取反与注释；显式 read 仍可读。"""
    root = workspace.root_dir
    repo = root / "repo"
    (repo / "out").mkdir(parents=True)
    (repo / "logs").mkdir()
    (repo / "src").mkdir()

    (repo / ".gitignore").write_text(
        "# 注释行\n*.log   \n!important.log\nout/\n/root_only.txt\nlogs/*\n!logs/keep.txt\n",
        encoding="utf-8",
    )
    (repo / "debug.log").write_text("needle in debug", encoding="utf-8")
    (repo / "important.log").write_text("needle in important", encoding="utf-8")
    (repo / "out" / "artifact.txt").write_text("needle in out", encoding="utf-8")
    (repo / "root_only.txt").write_text("needle root only", encoding="utf-8")
    (repo / "src" / "root_only.txt").write_text("needle nested allowed", encoding="utf-8")
    (repo / "logs" / "drop.txt").write_text("needle drop", encoding="utf-8")
    (repo / "logs" / "keep.txt").write_text("needle keep", encoding="utf-8")

    tools = tools_by_name(workspace)
    listed = tools["workspace_list"].invoke({"directory": "repo"})
    assert "repo/important.log" in listed
    assert "repo/src/root_only.txt" in listed
    assert "repo/logs/keep.txt" in listed
    assert "debug.log" not in listed
    assert "artifact.txt" not in listed
    assert "repo/root_only.txt" not in listed
    assert "drop.txt" not in listed

    searched = tools["workspace_search"].invoke({"query": "needle", "directory": "repo"})
    assert "repo/important.log:1:" in searched
    assert "repo/src/root_only.txt:1:" in searched
    assert "repo/logs/keep.txt:1:" in searched
    assert "debug.log" not in searched
    assert "artifact.txt" not in searched
    assert "drop.txt" not in searched

    # 显式 workspace_read 仍可直接读取被 .gitignore 忽略的普通文件
    assert "needle in debug" in tools["workspace_read"].invoke({"path": "repo/debug.log"})


def test_nested_gitignore_scoping_and_git_exclude(workspace) -> None:  # type: ignore[no-untyped-def]
    """嵌套 .gitignore 仅作用于子目录，不影响兄弟目录；同时继承父目录与 .git/info/exclude。"""
    root = workspace.root_dir
    repo = root / "proj"
    (repo / ".git" / "info").mkdir(parents=True)
    (repo / ".git" / "info" / "exclude").write_text("*.local\n", encoding="utf-8")
    (repo / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (repo / "pkg_a").mkdir()
    (repo / "pkg_b").mkdir()
    (repo / "pkg_a" / ".gitignore").write_text("*.gen.py\n", encoding="utf-8")

    (repo / "pkg_a" / "a.gen.py").write_text("x", encoding="utf-8")
    (repo / "pkg_a" / "a.tmp").write_text("x", encoding="utf-8")
    (repo / "pkg_a" / "a.local").write_text("x", encoding="utf-8")
    (repo / "pkg_a" / "ok.py").write_text("x", encoding="utf-8")
    (repo / "pkg_b" / "b.gen.py").write_text("x", encoding="utf-8")

    tools = tools_by_name(workspace)
    listed = tools["workspace_list"].invoke({"directory": "proj"})
    assert "proj/pkg_a/ok.py" in listed
    assert "proj/pkg_b/b.gen.py" in listed
    assert "a.gen.py" not in listed
    assert "a.tmp" not in listed
    assert "a.local" not in listed

    # 直接以子目录为起点，同样继承父目录的 .gitignore 与 .git/info/exclude
    sub_listed = tools["workspace_list"].invoke({"directory": "proj/pkg_a"})
    assert "proj/pkg_a/ok.py" in sub_listed
    assert "a.tmp" not in sub_listed
    assert "a.local" not in sub_listed


def test_gitignore_negation_cannot_bypass_permission_policy(
    settings_factory,  # type: ignore[no-untyped-def]
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """安全底线：.gitignore 里的 !.env 绝不能绕过 agent.permissions 拒绝规则。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".gitignore").write_text("!.env\n", encoding="utf-8")
    (ws / ".env").write_text("API_SECRET=hunter2\n", encoding="utf-8")
    (ws / "main.py").write_text("API_SECRET = 'placeholder'\n", encoding="utf-8")

    settings = settings_factory(
        config_yaml=(
            "filesystem:\n"
            f'  root_dir: "{ws.as_posix()}"\n'
            "agent:\n"
            "  permissions:\n"
            "    - operations: [read]\n"
            '      paths: ["/**/.env"]\n'
            "      mode: deny\n"
        )
    )
    tools = tools_by_name(settings)

    assert ".env" not in tools["workspace_list"].invoke({})
    res = tools["workspace_search"].invoke({"query": "API_SECRET"})
    assert "main.py:1:" in res
    assert "hunter2" not in res
