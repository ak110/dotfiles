import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
from agent_toolkit._git import command as git_command

from scripts.verification_scan_rules import scan_files

_PACKAGE_ROOT = Path(__file__).resolve().parent
_SUBPROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output"}


def _literal(node: ast.expr | None) -> object:
    if isinstance(node, ast.Constant):
        return node.value
    return None


def _allows_conditional(node: ast.expr | None, expected: str) -> bool:
    return (
        _literal(node) == expected
        or isinstance(node, ast.IfExp)
        and _literal(node.body) == expected
        and _literal(node.orelse) is None
    )


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "本体Pythonのうち`subprocess`を含む全ファイルのASTで全text subprocessのencoding/errorsを検査し、"
        "任意の新規呼出しも検出する（手元の負荷時にCPU合計1.29秒）。"
    ),
)
def test_text_subprocesses_use_utf8_with_replacement() -> None:
    """テキストモードの全呼び出しでUTF-8と置換処理を明示する。"""
    violations: list[str] = []
    for path in scan_files(__file__):
        source = path.read_text(encoding="utf-8")
        # テキストモードの起動は、呼び出しと、次のいずれかのキーワードを本文に持つ。  pyfltr: allow-comment
        if "subprocess." not in source or not any(name in source for name in ("encoding", "text=", "universal_newlines")):
            continue
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if type(node) is not ast.Call:
                continue
            function = node.func
            if not (
                isinstance(function, ast.Attribute)
                and isinstance(function.value, ast.Name)
                and function.value.id == "subprocess"
                and function.attr in _SUBPROCESS_CALLS
            ):
                continue
            keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg is not None}
            text_value = _literal(keywords.get("text"))
            universal_value = _literal(keywords.get("universal_newlines"))
            text_mode = "encoding" in keywords or (text_value is not False and "text" in keywords) or universal_value is True
            if not text_mode:
                continue
            if not _allows_conditional(keywords.get("encoding"), "utf-8") or not _allows_conditional(
                keywords.get("errors"), "replace"
            ):
                relative = path.relative_to(_PACKAGE_ROOT.parent)
                violations.append(f"{relative}:{node.lineno}")

    assert not violations


def test_git_text_output_replaces_invalid_utf8(tmp_path: Path, monkeypatch) -> None:
    """UTF-8として不正なbyteを置換文字へ変換する。"""
    if os.name == "nt":
        monkeypatch.setattr(
            git_command,
            "command_line",
            lambda _args: [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff')"],
        )
    else:
        git = tmp_path / "git"
        git.write_bytes(b"#!/bin/sh\nprintf '\\377'\n")
        git.chmod(0o755)
        monkeypatch.setenv("PATH", os.fspath(tmp_path))

    result = git_command.run(["ignored"], tmp_path, capture_output=True, text=True)

    assert isinstance(result, subprocess.CompletedProcess)
    assert result.stdout == "\ufffd"
