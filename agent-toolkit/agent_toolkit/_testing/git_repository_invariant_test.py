from __future__ import annotations

import ast
import pathlib


def _direct_git_init_lines(source: str) -> list[int]:
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args or not isinstance(node.args[0], (ast.List, ast.Tuple)):
            continue
        argv = node.args[0].elts
        if (
            len(argv) >= 2
            and isinstance(argv[0], ast.Constant)
            and argv[0].value == "git"
            and any(isinstance(word, ast.Constant) and word.value == "init" for word in argv[1:])
        ):
            lines.append(node.lineno)
    return lines


def test_git_initialization_is_owned_by_shared_test_helper() -> None:
    assert _direct_git_init_lines('subprocess.run(["git", "init", "repo"])') == [1]
    assert _direct_git_init_lines('runner(["git", "-C", "repo", "init", "--bare"])') == [1]
    assert not _direct_git_init_lines("git_repository.init_repository(path)")
    root = pathlib.Path(__file__).resolve().parents[2]
    violations = [
        f"{path.relative_to(root)}:{line}"
        for path in root.rglob("*_test.py")
        if '"init"' in (source := path.read_text(encoding="utf-8")) or "'init'" in source
        for line in _direct_git_init_lines(source)
    ]
    assert not violations, "初期化は_testing/git_repository.pyへ集約する: " + ", ".join(violations)
