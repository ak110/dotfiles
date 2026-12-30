"""試験ごとに配ると、どの分割も全ファイルを読み込んでから大半を捨てる。
CIではこの収集に1分割あたり約75〜110秒かかっていた。 pyfltr: allow-comment(判断の理由)
"""

import fnmatch
import json
import math
import os
import pathlib
from collections.abc import Iterable, Mapping
from typing import Any

import pytest

_ASSIGNMENTS = pytest.StashKey[tuple[int, dict[str, int]]]()
_WORKER_INPUT = "test_shard_files"
# 記録の所要が0に近いファイルも読み込みの時間を使うため、件数の偏りを防ぐ下駄を足す。 pyfltr: allow-comment(判断の理由)
_COLLECT_SECONDS = 0.2
_UNRECORDED_SECONDS = 0.5


def parse(value: str) -> tuple[int, int]:
    index_text, separator, count_text = value.partition("/")
    if separator and index_text.isdecimal() and count_text.isdecimal():
        index, count = int(index_text), int(count_text)
        if 1 <= index <= count:
            return index - 1, count
    raise pytest.UsageError(
        f"--test-shardの値が不正です: {value!r}。1以上COUNT以下のINDEXを`--test-shard=INDEX/COUNT`の形で指定してください"
    )


def file_seconds(record: pathlib.Path, platform: str) -> dict[str, float]:
    """試験ファイルごとの所要の記録を読む。同じファイルでもWindowsでは所要の比が違うため、OS別に持つ。
    pyfltr: allow-comment(判断の理由)
    """
    seconds = json.loads(record.read_text(encoding="utf-8")).get(f"{platform}_files", {}) if record.exists() else {}
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
        for value in seconds.values()
    ):
        raise pytest.UsageError(f"{record.name}の所要が不正です。0以上の有限値で再生成してください")
    return seconds


def assign(
    files: Iterable[str], seconds: Mapping[str, float], count: int, idle: frozenset[str] = frozenset()
) -> dict[str, int]:
    weights = {
        path: _COLLECT_SECONDS + (0.0 if path in idle else seconds.get(path, _UNRECORDED_SECONDS)) for path in set(files)
    }
    totals = [0.0] * count
    assignments: dict[str, int] = {}
    for path in sorted(weights, key=lambda path: (-weights[path], path)):
        shard = min(range(count), key=lambda index: (totals[index], index))
        assignments[path] = shard
        totals[shard] += weights[path]
    return assignments


def _matches(path: pathlib.Path, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(path.name, pattern) for pattern in patterns)


def _key(path: pathlib.Path, root: pathlib.Path) -> str:
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()


def _argument_path(config: pytest.Config, argument: str) -> pathlib.Path:
    return pathlib.Path(os.path.abspath(config.invocation_params.dir / argument.partition("::")[0]))


def _test_files(config: pytest.Config) -> dict[str, pathlib.Path]:
    patterns, skipped = config.getini("python_files"), config.getini("norecursedirs")
    found: dict[str, pathlib.Path] = {}
    for argument in config.args:
        path = _argument_path(config, argument)
        if not path.is_dir():
            found[_key(path, config.rootpath)] = path
            continue
        for directory, names, files in os.walk(path):
            names[:] = [name for name in names if not any(fnmatch.fnmatch(name, pattern) for pattern in skipped)]
            for name in files:
                candidate = pathlib.Path(directory, name)
                if _matches(candidate, patterns):
                    found[_key(candidate, config.rootpath)] = candidate
    return found


def _deselected(path: pathlib.Path, markexpr: str) -> bool:
    marker = "windows" if markexpr == "windows" else "browser"
    if marker not in markexpr or not path.is_file():
        return False
    return (f"pytest.mark.{marker}" in path.read_text(encoding="utf-8")) == (f"not {marker}" in markexpr)


def configure(config: pytest.Config, record: pathlib.Path) -> None:
    if (value := config.getoption("test_shard")) is None:
        return
    index, count = parse(value)
    if hasattr(config, "workerinput"):
        assignments = config.workerinput[_WORKER_INPUT]  # type: ignore[attr-defined]
    else:
        markexpr = config.getoption("markexpr")
        seconds = file_seconds(record, "windows" if markexpr == "windows" else "linux")
        files = _test_files(config)
        idle = frozenset(key for key, path in files.items() if _deselected(path, markexpr))
        assignments = assign(files, seconds, count, idle)
    config.stash[_ASSIGNMENTS] = (index, assignments)
    # xdistのワーカーは元の起動引数を受け取るため、コントローラーとワーカーのそれぞれで外す。 pyfltr: allow-comment(外部制約)
    config.args[:] = [
        argument
        for argument in config.args
        if (path := _argument_path(config, argument)).is_dir() or assignments[_key(path, config.rootpath)] == index
    ]


def belongs_to_other_shard(path: pathlib.Path, config: pytest.Config) -> bool:
    if (assigned := config.stash.get(_ASSIGNMENTS, None)) is None or not _matches(path, config.getini("python_files")):
        return False
    index, assignments = assigned
    return assignments.get(_key(path, config.rootpath), 0) != index


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    if (assigned := node.config.stash.get(_ASSIGNMENTS, None)) is not None:
        node.workerinput[_WORKER_INPUT] = assigned[1]
