"""公開ヘルプ・スキル・利用ガイドの完全な実行例を実物から抽出し、実際のparserで受理されるかを確かめる。

引数の定義は各`build_parser`だけが持つ。文法を写した別のschemaや実行時の監視は、同期する先を増やすため使わない。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import argparse
import contextlib
import io
import pathlib
import re
from collections.abc import Iterator

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import run_script
from agent_toolkit._common.shell_segments import split_bash_commands
from agent_toolkit._common.shell_tokens import split_words, strip_redirections


class _ParserCaptured(Exception):
    def __init__(self, parser: argparse.ArgumentParser) -> None:
        super().__init__(parser.prog)
        self.parser = parser


def registered_parser(script_name: str) -> argparse.ArgumentParser:

    def capture(self: argparse.ArgumentParser, *args: object, **kwargs: object) -> argparse.Namespace:
        del args, kwargs
        raise _ParserCaptured(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(argparse.ArgumentParser, "parse_args", capture)
        try:
            run_script.dispatch(argparse.Namespace(script_name=script_name, script_args=[]))
        except _ParserCaptured as captured:
            return captured.parser
    raise AssertionError(f"登録スクリプトがparserを構築しなかった: {script_name}")


def examples(text: str) -> Iterator[tuple[int, str]]:
    pending = ""
    start = 0
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if pending:
            pending += " " + line.removesuffix("\\").strip()
        elif line.startswith("atk "):
            start = number
            pending = line.removesuffix("\\").strip()
        else:
            continue
        if line.endswith("\\"):
            continue
        yield start, pending
        pending = ""
    assert not pending, f"未完の継続行: {start}"


def help_examples(epilog: str) -> Iterator[tuple[int, str]]:
    sections: list[str] = []
    executable = False
    for line in epilog.splitlines():
        if line and not line.startswith((" ", "\t")) and line.endswith(":"):
            executable = line in {"実行例:", "実値の取得:"}
        sections.append(line if executable else "")
    return examples("\n".join(sections))


def example_argv(command: str) -> list[str]:
    command = re.sub(r"\$\([^()]*\)", "/absolute/example", command)
    command = re.sub(r"<(?:round|ラウンド番号|正の有限秒数|秒数|N)>", "1", command)
    command = command.replace("<40桁のSHA>", "a" * 40)
    command = re.sub(r"<[^<>]*絶対パス>", "/absolute/example", command)
    command = command.replace("<WIのファイル名>", "20260101-000000-001.md")
    command = command.replace("<リポジトリの識別子>", "github.com/example/repo")
    command = command.replace("<保存済み計画の相対パス>", "2026/01/example.md")
    command = re.sub(r"<[^<>]+>", "example", command)

    commands = split_bash_commands(command)
    if not commands:
        return []
    segment = commands[0][1]
    words = split_words(segment)
    comment = next((index for index, word in enumerate(words) if segment[word.start] == "#"), len(words))
    return list(strip_redirections(words[:comment]))


def validate_example(command: str, *, source: str, parsers: dict[str, argparse.ArgumentParser] | None = None) -> None:
    argv = example_argv(command)
    assert argv and argv[0] == "atk", (source, command)
    diagnostic = io.StringIO()
    with contextlib.redirect_stderr(diagnostic), contextlib.redirect_stdout(io.StringIO()):
        try:
            root = parsers.get("atk") if parsers is not None else None
            if root is None:
                root = atk._build_parser()
                if parsers is not None:
                    parsers["atk"] = root
            args = root.parse_args(argv[1:])
            if args.command == "run-script":
                script = args.script_name
                parser = parsers.get(script) if parsers is not None else None
                if parser is None:
                    parser = registered_parser(script)
                    if parsers is not None:
                        parsers[script] = parser
                script_args = args.script_args
                if script_args[:1] == ["--"]:
                    script_args = script_args[1:]
                parser.parse_args(script_args)
        except SystemExit as error:
            assert error.code == 0, f"{source}: {command}\n{diagnostic.getvalue()}"


def validate_document(path: pathlib.Path, *, parsers: dict[str, argparse.ArgumentParser] | None = None) -> int:
    count = 0
    for line, command in examples(path.read_text(encoding="utf-8")):
        validate_example(command, source=f"{path}:{line}", parsers=parsers)
        count += 1
    return count
