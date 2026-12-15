"""出力の案内に書いた`atk`のサブコマンドとオプションが、CLIの定義に実在することを確かめる。

拒否や警告の案内が存在しないオプションを勧めると、読んだ担当やユーザーが案内どおりに直せない
（2026-12-14、`atk wi edit --body-file`の拒否が`atk wi add`の`--question-file`を案内した）。
ソースの文字列（f-stringを含む）にある`` `atk ...` ``の形の参照を全て取り出し、サブコマンドの並びと`--`で始まる
オプションを照合する。`--`より後ろはスクリプトへ渡す引数のため照合しない。
pyfltr: allow-comment
"""

import ast
import io
import pathlib
import re
import tokenize

from agent_toolkit.atk_help_test import _walk_commands

_PACKAGE = pathlib.Path(__file__).parent
_REFERENCE = re.compile(r"`(atk [^`]*)`")
_EMBEDDED = "\x00"
"""f-stringの埋め込みの位置。

サブコマンド名の位置に来たら、どのサブコマンドか分からないため照合しない。
pyfltr: allow-comment
"""


def _strings(source: str) -> list[tuple[int, str]]:
    """文字列リテラルとf-string（埋め込みは`_EMBEDDED`に置き換える）のうち参照を含み得るものを返す。  pyfltr: allow-comment"""
    found: list[tuple[int, str]] = []
    parts: list[tuple[bool, str]] = []
    start_line = 0
    in_fstring = 0
    brace_depth = 0
    candidate = False

    def flush() -> None:
        nonlocal candidate
        if parts and candidate:
            chunks: list[str] = []
            for is_raw_literal, text in parts:
                if is_raw_literal:
                    value = ast.literal_eval(text)
                    if isinstance(value, str):
                        chunks.append(value)
                else:
                    chunks.append(text)
            joined = "".join(chunks)
            if "`atk " in joined:
                found.append((start_line, joined))
        parts.clear()
        candidate = False

    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        token_type = token.type
        if token_type == tokenize.FSTRING_START:
            if in_fstring == 0 and not parts:
                start_line = token.start[0]
            in_fstring += 1
        elif token_type == tokenize.FSTRING_MIDDLE:
            if in_fstring == 1:
                if "`" in token.string or "atk" in token.string:
                    candidate = True
                parts.append((False, token.string))
        elif token_type == tokenize.FSTRING_END:
            in_fstring -= 1
        elif in_fstring > 0:
            if token_type == tokenize.OP and token.string == "{":
                if brace_depth == 0 and in_fstring == 1:
                    parts.append((False, _EMBEDDED))
                brace_depth += 1
            elif token_type == tokenize.OP and token.string == "}":
                brace_depth -= 1
        elif token_type == tokenize.STRING:
            if not parts:
                start_line = token.start[0]
            if "`" in token.string or "atk" in token.string:
                candidate = True
            parts.append((True, token.string))
        elif token_type in (tokenize.NL, tokenize.COMMENT):
            continue
        else:
            flush()
    flush()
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
    problems: list[str] = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        if path.name.endswith("_test.py") or "_testing" in path.parts:
            continue
        source = path.read_text(encoding="utf-8")
        if "`atk " not in source:
            continue
        for line, text in _strings(source):
            for problem in _mismatches(text, commands):
                problems.append(f"{path.relative_to(_PACKAGE)}:{line}: {problem}")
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
    extracted = _strings(
        'a = "x `atk wi " "edit --unknown`"\nb = f"`atk config {sub} --missing`"\nc = b"`atk wi --bytes-ignored`"\n'
    )
    assert extracted == [(1, "x `atk wi edit --unknown`"), (2, "`atk config \x00 --missing`")]
