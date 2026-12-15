"""出力の案内に書いた`atk`のサブコマンドとオプションが、CLIの定義に実在することを確かめる。

拒否や警告の案内が存在しないオプションを勧めると、読んだ担当やユーザーが案内どおりに直せない
（2026-12-14、`atk wi edit --body-file`の拒否が`atk wi add`の`--question-file`を案内した）。
ソースの文字列（f-stringを含む）にある`` `atk ...` ``の形の参照を全て取り出し、サブコマンドの並びと`--`で始まる
オプションを照合する。`--`より後ろはスクリプトへ渡す引数のため照合しない。
pyfltr: allow-comment
"""

import ast
import dataclasses
import io
import pathlib
import re
import tokenize

from agent_toolkit.atk_help_test import _walk_commands

_PACKAGE = pathlib.Path(__file__).parent
_REFERENCE = re.compile(r"`(atk [^`]*)`")
_EMBEDDED = "\x00"
"""f-stringの埋め込みの位置。

サブコマンド名の位置に入ると、どのサブコマンドか分からないため照合しない。
pyfltr: allow-comment
"""


@dataclasses.dataclass
class _LiteralFrame:
    """隣接文字列リテラルまたはf-string 1塊の収集中状態。  pyfltr: allow-comment"""

    start_line: int = 0
    parts: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    candidate: bool = False
    in_fstring: bool = False
    f_raw: bool = False
    f_quote: str = '"'
    brace_depth: int = 0
    expr_braces: int = 0


def _decode_fstring_middle(text: str, *, is_raw: bool, quote: str) -> str:
    decoded = text if is_raw else ast.literal_eval(f"{quote}{text}{quote}")
    return decoded.replace("{{", "{").replace("}}", "}")


def _flush_frame(frame: _LiteralFrame, found: list[tuple[int, str]]) -> None:
    if frame.parts and frame.candidate:
        chunks: list[str] = []
        for kind, text in frame.parts:
            if kind == "literal":
                value = ast.literal_eval(text)
                if isinstance(value, str):
                    chunks.append(value)
            elif kind == "embedded":
                chunks.append(_EMBEDDED)
            else:
                _, raw_flag, quote = kind.split(":", 2)
                chunks.append(_decode_fstring_middle(text, is_raw=raw_flag == "1", quote=quote))
        joined = "".join(chunks)
        if "`atk " in joined:
            found.append((frame.start_line, joined))
    frame.parts.clear()
    frame.candidate = False
    frame.start_line = 0


def _strings(source: str) -> list[tuple[int, str]]:
    """文字列リテラルとf-string（埋め込みは`_EMBEDDED`に置き換える）のうち参照を含み得るものを返す。  pyfltr: allow-comment"""
    found: list[tuple[int, str]] = []
    stack: list[_LiteralFrame] = [_LiteralFrame()]

    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        token_type = token.type
        frame = stack[-1]
        if token_type == tokenize.FSTRING_START:
            is_raw = "r" in token.string.lower()
            quote = token.string.lstrip("fFrR")
            if frame.in_fstring and frame.brace_depth > 0:
                frame = _LiteralFrame(start_line=token.start[0], in_fstring=True, f_raw=is_raw, f_quote=quote)
                stack.append(frame)
            else:
                if not frame.parts:
                    frame.start_line = token.start[0]
                frame.in_fstring = True
                frame.f_raw = is_raw
                frame.f_quote = quote
        elif token_type == tokenize.FSTRING_MIDDLE:
            if frame.in_fstring and frame.brace_depth == 0:
                if "`" in token.string or "atk" in token.string:
                    frame.candidate = True
                kind = f"f:{'1' if frame.f_raw else '0'}:{frame.f_quote}"
                frame.parts.append((kind, token.string))
        elif token_type == tokenize.FSTRING_END:
            frame.in_fstring = False
        elif token_type == tokenize.OP and token.string == "{":
            if frame.in_fstring:
                if frame.brace_depth == 0:
                    frame.parts.append(("embedded", ""))
                frame.brace_depth += 1
                stack.append(_LiteralFrame())
            else:
                _flush_frame(frame, found)
                frame.expr_braces += 1
        elif token_type == tokenize.OP and token.string == "}":
            if not frame.in_fstring and frame.expr_braces > 0:
                _flush_frame(frame, found)
                frame.expr_braces -= 1
            elif len(stack) > 1 and not frame.in_fstring:
                _flush_frame(frame, found)
                stack.pop()
                stack[-1].brace_depth -= 1
        elif token_type == tokenize.STRING:
            if not frame.parts:
                frame.start_line = token.start[0]
            if "`" in token.string or "atk" in token.string:
                frame.candidate = True
            frame.parts.append(("literal", token.string))
        elif token_type in (tokenize.NL, tokenize.COMMENT):
            continue
        elif not frame.in_fstring:
            _flush_frame(frame, found)
    while stack:
        _flush_frame(stack.pop(), found)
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
        'a = "x `atk wi " "edit --unknown`"\n'
        'b = f"`atk config {sub} --missing`"\n'
        'c = b"`atk wi --bytes-ignored`"\n'
        "d = f\"結果: {'`atk wi edit --unknown`' if cond else 'なし'}\"\n"
        "e = f\"詳細: {f'`atk wi edit {x} --unknown`'}\"\n"
        'g = f"`atk config {sub:>10} --reason`"\n'
        'h = f"`atk wi edit\\n--unknown`"\n'
    )
    assert extracted == [
        (1, "x `atk wi edit --unknown`"),
        (2, "`atk config \x00 --missing`"),
        (4, "`atk wi edit --unknown`"),
        (5, "`atk wi edit \x00 --unknown`"),
        (6, "`atk config \x00 --reason`"),
        (7, "`atk wi edit\n--unknown`"),
    ]
