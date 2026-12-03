import shlex
from collections.abc import Iterable
from typing import NamedTuple

_REUSABLE_SUBCOMMANDS = frozenset({"run", "ci", "fast"})

NON_NARROWING_FLAGS = frozenset(
    {
        "--no-fix",
        "--ui",
        "--no-ui",
        "--quiet",
        "--no-quiet",
        "-v",
        "--verbose",
        "--exit-zero-even-if-formatted",
        "--fail-fast",
        "--no-cache",
        "--no-exclude",
        "--no-always-targets",
    }
)
# 値を取る引数のうち、試験の対象を変えないもの。`--commands`はpytestの成功を別に確かめるため受け入れる。  pyfltr: allow-comment
NEUTRAL_VALUE_OPTIONS = frozenset({"--output-format", "--commands"})
# 並列数と打ち切り数だけを変える `--pytest-args`（`-n 2 --maxfail=10` など）を受け入れる。  pyfltr: allow-comment
# 打ち切り数は失敗時だけ作用し、pytestの成功を要件とする再利用の判定では対象を狭めない。  pyfltr: allow-comment
_NEUTRAL_PYTEST_OPTIONS = frozenset({"-n", "--numprocesses", "--maxfail"})


def pytest_basetemp(args: Iterable[str]) -> str | None:
    return pytest_options(args).basetemp


class PytestOptions(NamedTuple):
    basetemp: str | None
    workers: int | str | None
    maxfail: int | None


def pytest_options(args: Iterable[str]) -> PytestOptions:
    tokens = iter(args)
    basetemp = None
    workers: int | str | None = None
    maxfail = None
    for token in tokens:
        name, separator, value = token.partition("=")
        if not separator:
            value = next(tokens, "")
        if name == "--basetemp" and value and basetemp is None:
            basetemp = value
        elif name not in _NEUTRAL_PYTEST_OPTIONS:
            raise ValueError("試験範囲を変えない引数と確認できない")
        elif name != "--maxfail" and value == "auto":
            workers = value
        elif value.isdecimal() and len(value) <= 10:
            if name == "--maxfail":
                maxfail = int(value)
            else:
                workers = int(value)
        else:
            raise ValueError("pytestのワーカー数か最大失敗数を確認できない")
    return PytestOptions(basetemp, workers, maxfail)


class RunOptions(NamedTuple):
    basetemp: str | None
    no_fix: bool
    jsonl: bool


def run_options(argv: object, *, disable_pytest: bool = False) -> RunOptions:
    if not isinstance(argv, list) or any(not isinstance(token, str) for token in argv):
        raise ValueError("argvが文字列配列でない")
    if not argv or argv[0] not in _REUSABLE_SUBCOMMANDS:
        raise ValueError("argvの先頭はrun、ci、fastのいずれかにする")
    pytest_args = None
    no_fix = jsonl = False
    tokens = iter(argv[1:])
    for token in tokens:
        if token == "--no-fix":
            no_fix = True
        if token in NON_NARROWING_FLAGS:
            continue
        if token in NEUTRAL_VALUE_OPTIONS:
            option_value = next(tokens, None)
            if token == "--output-format":
                jsonl = option_value == "jsonl"
            if option_value is None:
                raise ValueError(f"argv不適合: {token}の値が無い")
            continue
        if token.startswith("--output-format="):
            jsonl = token == "--output-format=jsonl"
        if token.split("=", 1)[0] in NEUTRAL_VALUE_OPTIONS and "=" in token:
            continue
        if disable_pytest and token == "--disable=pytest":
            continue
        name, separator, value = token.partition("=")
        if name == "--pytest-args":
            if pytest_args is not None:
                raise ValueError("argv不適合: --pytest-argsは1回だけ指定する")
            pytest_args = value if separator else next(tokens, None)
            if pytest_args is None:
                raise ValueError("argv不適合: --pytest-argsの値が無い")
            continue
        if token.startswith("-"):
            raise ValueError(f"argv不適合: {token}は試験範囲を変えない引数と確認できない")
    try:
        value = pytest_basetemp(shlex.split(pytest_args or ""))
    except ValueError as error:
        raise ValueError(f"argv不適合: --pytest-args={pytest_args}: {error}") from error
    return RunOptions(value, no_fix, jsonl)
