"""出力の案内に書いた`atk`のサブコマンドとオプションが、CLIの定義に実在することを確かめる。

拒否や警告の案内が存在しないオプションを勧めると、読んだ担当やユーザーが案内どおりに直せない
（2026-12-14、`atk wi edit --body-file`の拒否が`atk wi add`の`--question-file`を案内した）。
ソースの文字列（f-stringを含む）にある`` `atk ...` ``の形の参照を全て取り出し、サブコマンドの並びと`--`で始まる
オプションを照合する。`--`より後ろはスクリプトへ渡す引数のため照合しない。
pyfltr: allow-comment
"""

import ast
import pathlib
import re

from agent_toolkit.atk_help_test import _walk_commands

_PACKAGE = pathlib.Path(__file__).parent
_REFERENCE = re.compile(r"`(atk [^`]*)`")
_EMBEDDED = "\x00"
"""f-stringの埋め込みの位置。

サブコマンド名の位置に来たら、どのサブコマンドか分からないため照合しない。
pyfltr: allow-comment
"""


def _strings(tree: ast.AST) -> list[tuple[int, str]]:
    """文字列定数とf-string（埋め込みは`_EMBEDDED`に置き換える）を行番号付きで返す。  pyfltr: allow-comment"""
    joined_parts: set[int] = set()
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(
                part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else _EMBEDDED
                for part in node.values
            )
            joined_parts.update(id(part) for part in node.values)
            found.append((node.lineno, text))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in joined_parts:
            found.append((node.lineno, node.value))
    return found


def _mismatches(text: str, commands: dict[str, set[str]]) -> list[str]:
    problems = []
    for match in _REFERENCE.finditer(text):
        tokens = match.group(1).split()
        if "--" in tokens:
            tokens = tokens[: tokens.index("--")]
        command = next(
            (" ".join(tokens[:size]) for size in range(len(tokens), 0, -1) if " ".join(tokens[:size]) in commands),
            None,
        )
        if (
            command is not None
            and tokens[len(command.split()) :][:1] == [_EMBEDDED]
            and any(name.startswith(f"{command} ") for name in commands)
        ):
            continue
        if command is None:
            problems.append(f"サブコマンドが無い: {match.group(1)}")
            continue
        problems.extend(
            f"{command}に{token.split('=')[0]}が無い: {match.group(1)}"
            for token in tokens
            if token.startswith("--") and token.split("=")[0] not in commands[command]
        )
    return problems


def test_guidance_references_existing_atk_options() -> None:
    commands = {
        name: {option for action in parser._actions for option in action.option_strings}  # pylint: disable=protected-access
        for name, parser, _summary in _walk_commands()
    }
    problems = [
        f"{path.relative_to(_PACKAGE)}:{line}: {problem}"
        for path in sorted(_PACKAGE.rglob("*.py"))
        if not path.name.endswith("_test.py") and "_testing" not in path.parts
        for line, text in _strings(ast.parse(path.read_text(encoding="utf-8")))
        for problem in _mismatches(text, commands)
    ]
    assert not problems, "\n".join(problems)


def test_mismatch_detection_reports_unknown_option() -> None:
    commands = {"atk wi edit": {"--body-file"}, "atk wi add": {"--question-file"}}
    assert _mismatches("`atk wi edit X --question-file <JSON>`", commands) == [
        "atk wi editに--question-fileが無い: atk wi edit X --question-file <JSON>"
    ]
    assert _mismatches("`atk wi add --question-file=<JSON>`と`atk wi edit --body-file`", commands) == []
    assert _mismatches("`atk run-script x -- --anything`", {"atk run-script": set()}) == []
    nested = {"atk config": set(), "atk config set": {"--reason"}}
    assert _mismatches(f"`atk config {_EMBEDDED} --reason x`", nested) == [], "埋め込みのサブコマンドは照合しない"
    assert _mismatches(f"`atk config set {_EMBEDDED} --missing`", nested) == [
        "atk config setに--missingが無い: atk config set \x00 --missing"
    ]
