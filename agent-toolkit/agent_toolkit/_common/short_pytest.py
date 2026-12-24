"""少数の試験だけを指定したpytestを、共有実行枠とは別の小さな上限で実行する。  pyfltr: allow-comment

共有実行枠（pyfltrの`execution_slot`、ホスト全体で2つ）は統合時検証などの長い検証も持つ。
試験を数件だけ指定した実行が長い検証の終わりを待たないよう、専用の枠（上限`CONCURRENCY`）で動かし、
xdistのworkerを使わせずに最大CPUを`MAX_CPUS`へ固定する。判定と理由はdocs/development/design-packages.md「テストの実行環境の隔離」にある。
"""

from __future__ import annotations

import collections.abc
import contextlib
import functools
import os
import pathlib
import re

import psutil
from pyfltr.command import execution_slot

from agent_toolkit._common import json_file

MAX_TARGETS = 5
MAX_RECORDED_SECONDS = 30.0
CONCURRENCY = 1
"""専用の枠の数。ホスト全体で同時に動く少数の試験の実行の上限である。  pyfltr: allow-comment"""
MAX_CPUS = CONCURRENCY
"""専用の枠で同時に動く実行が使う最大CPU。各実行はxdistのworkerを使わず1プロセスで動く。  pyfltr: allow-comment"""
LOCK_DIRNAME = "short-pytest"
EXHAUSTIVE_LOCK_DIRNAME = "unshared-pytest"
"""網羅検査など、長く動く1プロセスの試験の枠。ホスト全体で1つずつ動かす。  pyfltr: allow-comment

共有実行枠で動かすと、数十分の間、短い検査を待たせる（2026年12月23日、静的検査が9分待って時間切れになった）。
"""
LAUNCH_ENV = "AGENT_TOOLKIT_SHORT_PYTEST_LAUNCH"
"""`atk run-command`が専用の枠を取って起動した子のpytestへ渡す印。子はworkerを使わずに動く。  pyfltr: allow-comment"""

_DURATIONS = pathlib.Path(__file__).parents[1] / "_testing" / "test_durations.json"
# 引数だけで判定するときに、対象から外すpytestの選択肢。  pyfltr: allow-comment
# マーカー選択、分割、設定やプラグインの差し替えは長い実行と同じに扱う。  pyfltr: allow-comment
# プラグインを外すだけの`-p no:<plugin>`は対象に数える。ただし少数の試験の上限を担うプラグイン  pyfltr: allow-comment
# （専用の枠と判定を持つ共通pytestプラグインと、それが登録する`dotfiles-`の補助、workerを扱うxdist、  pyfltr: allow-comment
# 1つしかない専用の枠を止まった試験が持ち続けないよう打ち切るpytest-timeout）を外す指定は対象から外す。  pyfltr: allow-comment
_EXCLUDED_OPTIONS = ("-m", "--test-shard", "-p", "-c", "--config-file", "-o", "--override-ini", "--rootdir", "--pyargs")
_LIMIT_PLUGINS = frozenset({"xdist", "xdist.plugin", "xdist.looponfail", "timeout", "pytest_timeout"})
_LIMIT_PLUGIN_PREFIXES = ("agent_toolkit.", "dotfiles-")
# 引数だけで判定するときに、次の引数を選択肢の値として扱い、対象に数えない選択肢。  pyfltr: allow-comment
# `uv run --with pytest ...`のように、起動側の選択肢の値としての`pytest`はpytestの起動と数えない。  pyfltr: allow-comment
_LAUNCHER_VALUE_OPTIONS = frozenset({"--with", "--with-editable", "--from", "--package"})
_INTERLEAVINGS_NAME = re.compile(r"AGENT_TOOLKIT_[A-Z_]+_INTERLEAVINGS(?:_MUTANT)?")
"""網羅検査の重いシナリオを実行させる環境変数。  pyfltr: allow-comment

網羅検査の試験は変数が無いとskipするため、所要の記録は短い。変数を付けた実行は記録で測れず、専用の枠を長く占有するため少数と判定しない。
"""
_EXHAUSTIVE_COMMAND = re.compile(
    rf"(?:^|\s)(?:{_INTERLEAVINGS_NAME.pattern}=|(?:\S*[\\/])?python[\d.]*(?:\.exe)?\s+(?:\S*[\\/])?run_interleaving_mutants\.py\b)"
)
"""網羅検査の環境変数をコマンドの中で与える起動と、変異検査の起動。  pyfltr: allow-comment"""
_SECTIONED_COMMAND = re.compile(r"(?:^|\s)(?:\S*[\\/])?python[\d.]*(?:\.exe)?\s+(?:\S*[\\/])?interleaving_checks\.py\b")
"""区切りごとにpytestを起動し、それぞれが枠を取る網羅検査の起動。  pyfltr: allow-comment"""
_VALUE_OPTIONS = frozenset(
    {"-n", "--numprocesses", "--timeout", "-k", "--maxfail", "--tb", "-r", "--durations", "--durations-min", "--deselect"}
)


def lock_dir() -> pathlib.Path:
    return execution_slot.default_lock_dir() / LOCK_DIRNAME


def exhaustive_lock_dir() -> pathlib.Path:
    return execution_slot.default_lock_dir() / EXHAUSTIVE_LOCK_DIRNAME


def exhaustive_requested(environment: collections.abc.Iterable[str]) -> bool:
    """網羅検査の重いシナリオを選ぶ環境変数があるか。  pyfltr: allow-comment"""
    return any(_INTERLEAVINGS_NAME.fullmatch(name) for name in environment)


def removes_shared_plugin(arguments: collections.abc.Sequence[str]) -> bool:
    """引数が`addopts`を差し替え、共通pytestプラグインを読み直していないか。  pyfltr: allow-comment"""
    return any(argument.removeprefix("-o").startswith("addopts=") for argument in arguments) and not any(
        argument.removeprefix("-p") == "agent_toolkit._testing.pytest_plugin" for argument in arguments
    )


def launches_exhaustive_run(argv: collections.abc.Sequence[str], environment: collections.abc.Iterable[str]) -> bool:
    """argvが網羅検査の枠で動かす実行か。包んで起動する側の判定は、ここだけで決める。  pyfltr: allow-comment

    子と違う枠を選ぶと、子が網羅検査の枠を待つ間、包んだ側が共有実行枠を使わずに持ち続ける。
    """
    if _EXHAUSTIVE_COMMAND.search(" ".join(argv)):
        return True
    arguments = pytest_arguments(argv)
    return arguments is not None and (exhaustive_requested(environment) or removes_shared_plugin(arguments))


def takes_slots_by_section(argv: collections.abc.Sequence[str]) -> bool:
    """argvが、枠を区切りごとに取り直す実行か。外側で枠を取ると、子が継承して区切りで放せない。  pyfltr: allow-comment"""
    return _SECTIONED_COMMAND.search(" ".join(argv)) is not None


@functools.cache
def _recorded_durations() -> dict[str, float]:
    return json_file.read_object(_DURATIONS) or {}


def _recorded_seconds(nodeid: str, *, whole_file: bool) -> float:
    prefixes = (nodeid + "::",) if whole_file else (nodeid + "::", nodeid + "[")
    return sum(
        float(value)
        for key, value in _recorded_durations().items()
        if isinstance(value, (int, float)) and (key == nodeid or key.startswith(prefixes))
    )


def targets_are_short(targets: collections.abc.Sequence[str], invocation_dir: pathlib.Path, rootdir: pathlib.Path) -> bool:
    if not 1 <= len(targets) <= MAX_TARGETS or exhaustive_requested(os.environ):
        return False
    total = 0.0
    for target in targets:
        path_text, separator, test = target.partition("::")
        path = (invocation_dir / path_text).resolve()
        if not path_text.endswith(".py") or not path.is_file() or (separator and not test):
            return False
        try:
            relative = path.relative_to(rootdir.resolve()).as_posix()
        except ValueError:
            relative = path.as_posix()
        total += _recorded_seconds(f"{relative}::{test}" if separator else relative, whole_file=not separator)
    return total <= MAX_RECORDED_SECONDS


def pytest_arguments(argv: collections.abc.Sequence[str]) -> list[str] | None:
    """argvがpytestの起動なら、pytestへ渡る引数を返す。pytestでなければ`None`を返す。  pyfltr: allow-comment

    `pytest`・`uv run --frozen pytest`・`.venv/bin/pytest`・`python -m pytest`の形を認める。
    """
    for index, token in enumerate(argv):
        previous = argv[index - 1] if index else ""
        if pathlib.PureWindowsPath(token).name in {"pytest", "pytest.exe"} and previous not in _LAUNCHER_VALUE_OPTIONS:
            return list(argv[index + 1 :])
        if token == "-m" and argv[index + 1 : index + 2] == ["pytest"]:
            return list(argv[index + 2 :])
    return None


def requests_workers(arguments: collections.abc.Sequence[str]) -> bool:
    """起動引数でxdistのworkerを1つ以上求めたかを返す。明示の並列はユーザーの選択として保つ。  pyfltr: allow-comment"""
    for index, argument in enumerate(arguments):
        name, separator, value = argument.partition("=")
        if name in {"-n", "--numprocesses"}:
            value = value if separator else (arguments[index + 1] if index + 1 < len(arguments) else "")
        elif argument.startswith("-n") and len(argument) > 2:
            value = argument[2:]
        else:
            continue
        if value != "0":
            return True
    return False


def _disables_other_plugin(value: str) -> bool:
    """`-p`の値が、少数の試験の上限を担わないプラグインを外す指定かを返す。  pyfltr: allow-comment"""
    name = value.removeprefix("no:")
    return value.startswith("no:") and bool(name) and name not in _LIMIT_PLUGINS and not name.startswith(_LIMIT_PLUGIN_PREFIXES)


def arguments_are_short(arguments: collections.abc.Sequence[str], cwd: pathlib.Path) -> bool:
    """pytestの引数だけから、少数の試験の実行かを保守的に判定する。  pyfltr: allow-comment

    最終の判定は対象のpytestプラグインが設定を読んで行う。この判定が外れても、子のpytestが共有実行枠を待つだけで上限は守られる。
    値を取る選択肢は`_VALUE_OPTIONS`に挙げたものだけ次の引数を値として扱い、他の選択肢の値はファイルでないため対象から外れる。
    """
    if requests_workers(arguments):
        return False
    targets = []
    skip = False
    for index, argument in enumerate(arguments):
        if skip:
            skip = False
            continue
        if argument in _VALUE_OPTIONS:
            skip = True
            continue
        if argument == "-p" and _disables_other_plugin(arguments[index + 1] if index + 1 < len(arguments) else ""):
            skip = True
            continue
        if argument.startswith("-p") and _disables_other_plugin(argument[2:]):
            continue
        if argument.startswith("-"):
            if argument.split("=", 1)[0] in _EXCLUDED_OPTIONS or (
                argument[:2] in {"-m", "-p", "-c", "-o"} and len(argument) > 2
            ):
                return False
            continue
        targets.append(argument)
    return targets_are_short(targets, cwd, cwd)


def _ancestor_holds(directory: pathlib.Path) -> bool:
    try:
        ancestors = {process.pid for process in psutil.Process().parents()}
    except psutil.Error:
        return False
    return any(owner.pid in ancestors and owner.is_alive() for owner in execution_slot.read_owners(directory))


def ancestor_slot_directory() -> pathlib.Path | None:
    """祖先のプロセスが持つ枠の保存先を返す。持たなければ`None`を返す。  pyfltr: allow-comment

    祖先が枠を持つ実行は、同じ保存先の枠を継承し、新たに枠を取らない。
    祖先と別の枠を待つと、祖先の枠が空くのを待つ実行と互いに待ち合う。
    """
    for directory in (execution_slot.default_lock_dir(), lock_dir(), exhaustive_lock_dir()):
        if _ancestor_holds(directory):
            return directory
    return None


def take_launch_mark() -> bool:
    """`atk run-command`が専用の枠で起動したpytestかを返し、印を環境から消す。  pyfltr: allow-comment

    印は子のpytestだけが読み、試験が起動する入れ子のpytestへは引き継がない（明示した並列を保つ）。
    """
    return os.environ.pop(LAUNCH_ENV, None) == "1"


def uses_short_slot(short: bool) -> bool:
    """専用の枠を使うかを返す。`short`は呼出元が判定した、少数の試験の実行かどうかである。  pyfltr: allow-comment

    祖先が共有実行枠を持てば共有実行枠を継承し、専用の枠を持てば専用の枠を継承する。
    """
    inherited = ancestor_slot_directory()
    return inherited == lock_dir() if inherited is not None else short


def uses_exhaustive_slot(exhaustive: bool) -> bool:
    """網羅検査の枠を使うかを返す。祖先が枠を持てば、その枠を継承する。  pyfltr: allow-comment"""
    inherited = ancestor_slot_directory()
    return inherited == exhaustive_lock_dir() if inherited is not None else exhaustive


@contextlib.contextmanager
def hold(
    *,
    label: str | None = None,
    should_abort: collections.abc.Callable[[], bool] | None = None,
    on_wait: collections.abc.Callable[[execution_slot.SlotOwner | None], None] | None = None,
    on_wait_interval: execution_slot.WaitIntervalCallback | None = None,
    priority: bool = False,
    directory: pathlib.Path | None = None,
) -> collections.abc.Generator[None]:
    """専用の枠を取得し、抜けるまで保持する。引数は`execution_slot.hold`と同じ意味である。  pyfltr: allow-comment

    `directory`は枠の保存先で、省けば少数の試験の枠を使う。

    `execution_slot.hold`は取得時に枠の数を`PYFLTR_EXECUTION_SLOTS`から読むため、取得の間だけ`CONCURRENCY`を与える。
    """
    with contextlib.ExitStack() as stack:
        previous = os.environ.get(execution_slot.SLOTS_ENV)
        os.environ[execution_slot.SLOTS_ENV] = str(CONCURRENCY)
        try:
            stack.enter_context(
                execution_slot.hold(
                    label=label,
                    should_abort=should_abort,
                    on_wait=on_wait,
                    on_wait_interval=on_wait_interval,
                    lock_dir=lock_dir() if directory is None else directory,
                    priority=priority,
                )
            )
        finally:
            if previous is None:
                os.environ.pop(execution_slot.SLOTS_ENV, None)
            else:
                os.environ[execution_slot.SLOTS_ENV] = previous
        yield
