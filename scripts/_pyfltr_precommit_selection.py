"""統合時検証で、変わったファイルから実行する試験を選ぶ。  pyfltr: allow-comment"""

import ast
import os
import pathlib

from agent_toolkit._git import command as git_command

QUERY_TIMEOUT_SECONDS = 60

# serveの画面のスクリプトが変わったら、模擬DOMで動かすNodeの画面試験を変わった試験と同じく実行する。  pyfltr: allow-comment
# 画面のスクリプトと試験の模擬DOMの食い違いは、importでは選べずpush後のCIで初めて見つかったため。  pyfltr: allow-comment
_SCREEN_SCRIPT_DIRECTORY = "agent-toolkit/agent_toolkit/_atk/serve/static/"
_SCREEN_SCRIPT_RUNNER = "_run_node_ui"
_SCREEN_BROWSER_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("agents",), ("browser_agents*_test.py",)),
    (("plans", "app_plans"), ("browser_plans*_test.py",)),
    (("process_loop",), ("browser_process_loop*_test.py",)),
    (("session", "sessions", "app_sessions"), ("browser_session*_test.py",)),
    (("settings", "app_settings"), ("browser_settings*_test.py",)),
    (("usage",), ("browser_usage*_test.py",)),
    (("wi_push",), ("browser_wi*_test.py", "browser_web_push*_test.py")),
    (("wi", "app_wi"), ("browser_wi*_test.py",)),
    (("shell",), ("browser_shell*_test.py", "browser_preload_test.py", "browser_layout_stability_test.py")),
)


def _module_name(root: pathlib.Path, relative: str) -> str:
    path = pathlib.PurePosixPath(relative)
    parts = [] if path.name == "__init__.py" else [path.stem]
    directory = root / path.parent
    for name in reversed(path.parent.parts):
        if not (directory / "__init__.py").is_file():
            break
        parts.insert(0, name)
        directory = directory.parent
    return ".".join(parts)


def _imported_names(root: pathlib.Path, relative: str, tree: ast.Module) -> set[str]:
    package = _module_name(root, relative).split(".")[:-1]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*prefix, *(node.module.split(".") if node.module else [])])
            names.add(module)
            names.update(f"{module}.{alias.name}" if module else alias.name for alias in node.names)
    return names


def _used_modules(root: pathlib.Path, relative: str, cache: dict[str, set[str]]) -> set[str]:
    """ファイルが使うモジュール名を返す。

    importに加え、子プロセスへ渡す文字列のコード片のimport、`-m`へ渡す点付きのモジュール名、
    ファイル名で参照して起動する同じディレクトリのスクリプト（とそのimport）を含める。
    pyfltr: allow-comment
    """
    if relative in cache:
        return cache[relative]
    cache[relative] = set()
    try:
        tree = ast.parse((root / relative).read_text(encoding="utf-8"))
    except OSError, UnicodeError, SyntaxError, ValueError:
        return cache[relative]
    names = _imported_names(root, relative, tree)
    scripts: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        value = node.value
        if "import" in value:
            for line in value.splitlines():
                try:
                    names |= _imported_names(root, relative, ast.parse(line.strip()))
                except SyntaxError, ValueError:
                    continue
        elif value.endswith(".py") and "/" not in value and "\\" not in value:
            script = pathlib.PurePosixPath(relative).parent / value
            if (root / script).is_file():
                scripts.append(script.as_posix())
        elif "." in value and all(part.isidentifier() for part in value.split(".")):
            names.add(value)
    for script in scripts:
        names.add(_module_name(root, script))
        names |= _used_modules(root, script, cache)
    cache[relative] = names
    return names


def _is_test_support(relative: str) -> bool:
    path = pathlib.PurePosixPath(relative)
    return "_testing" in path.parts[:-1] or path.name == "conftest.py" or path.name.endswith(("_support.py", "_test.py"))


def importing_tests(root: pathlib.Path, base: str) -> list[str]:
    """変わったモジュールを使う試験を返す（統合時検証のlintの対象に加える）。

    試験の単位（`_used_modules`）と、試験がimportする試験の補助モジュール（`_testing/`配下、`*_support.py`、
    `*_test.py`、`conftest.py`）の単位を1段だけたどる。本体から本体へはたどらない（全体の試験に近づくため）。
    pyfltr: allow-comment
    """
    changed = git_command.run(
        ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, "HEAD", "--", "*.py"],
        root,
        capture_output=True,
        check=True,
        timeout=QUERY_TIMEOUT_SECONDS,
    ).stdout
    modules = {_module_name(root, os.fsdecode(name)) for name in changed.split(b"\0") if name}
    tracked = git_command.run(
        ["ls-files", "-z", "--", "*.py"], root, capture_output=True, check=True, timeout=QUERY_TIMEOUT_SECONDS
    ).stdout
    relatives = [os.fsdecode(name) for name in tracked.split(b"\0") if name and (root / os.fsdecode(name)).is_file()]
    supports = {_module_name(root, relative): relative for relative in relatives if _is_test_support(relative)}
    cache: dict[str, set[str]] = {}
    selected: list[str] = []
    for relative in relatives:
        if not relative.endswith("_test.py"):
            continue
        used = _used_modules(root, relative, cache)
        path = str(root / relative)
        if _module_name(root, relative) in modules or used & modules:
            selected.append(path)
            continue
        if any(_used_modules(root, supports[name], cache) & modules for name in used if name in supports):
            selected.append(path)
    return selected


def screen_browser_tests(root: pathlib.Path, paths: list[str]) -> list[str]:
    """変わったファイルにserveの静的資産があれば、対応する実ブラウザー試験のファイルを返す。

    画面固有のスクリプト・CSSは対応するグループの`browser_*_test.py`を選び、共通資産や未知のファイルは全件を選ぶ。
    pyfltr: allow-comment
    """
    directory = root / _SCREEN_SCRIPT_DIRECTORY
    static_files = [pathlib.Path(path) for path in paths if pathlib.Path(path).is_relative_to(directory)]
    if not static_files:
        return []
    serve_dir = directory.parent
    patterns: set[str] = set()
    for path in static_files:
        stem = path.stem
        matched = next(
            (
                globs
                for prefixes, globs in _SCREEN_BROWSER_GROUPS
                if any(stem == p or stem.startswith(p + "_") for p in prefixes)
            ),
            None,
        )
        if matched is None:
            patterns = {"browser_*_test.py"}
            break
        patterns.update(matched)
    found = {str(test_path) for pattern in patterns for test_path in serve_dir.glob(pattern) if test_path.is_file()}
    return sorted(found)


def screen_script_tests(root: pathlib.Path, paths: list[str]) -> list[str]:
    """変わったファイルにserveの画面のスクリプトがあれば、Nodeの画面試験のファイルを返す。

    pyfltr: allow-comment
    """
    directory = root / _SCREEN_SCRIPT_DIRECTORY
    if not any(pathlib.Path(path).is_relative_to(directory) for path in paths):
        return []
    listed = git_command.run(
        ["grep", "-l", "-F", _SCREEN_SCRIPT_RUNNER, "--", "*_test.py"],
        root,
        capture_output=True,
        timeout=QUERY_TIMEOUT_SECONDS,
    ).stdout
    return sorted(str(root / os.fsdecode(name)) for name in listed.splitlines() if name)
