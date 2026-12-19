"""CIのpytestの分割ごとのtestscope記録を、分割なしの1つの記録へまとめる。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import shutil

from check_rejection import Check


@dataclasses.dataclass(frozen=True)
class Shard:
    """CIのpytestの1分割と、その記録の成果物名。  pyfltr: allow-comment"""

    job: str
    index: int
    count: int

    @property
    def artifact(self) -> str:
        return f"{self.job}-testscope-{self.index}-of-{self.count}"

    @property
    def spec(self) -> str:
        return f"{self.index}/{self.count}"


# `ci.yaml`の`pytest-root`・`pytest-toolkit`の分割と対象。違いは`ci_pytest_fetch_test.py`が検出する。  pyfltr: allow-comment
SHARDS = (
    Shard("pytest-root", 1, 2),
    Shard("pytest-root", 2, 2),
    Shard("pytest-toolkit", 1, 8),
    Shard("pytest-toolkit", 2, 8),
    Shard("pytest-toolkit", 3, 8),
    Shard("pytest-toolkit", 4, 8),
    Shard("pytest-toolkit", 5, 8),
    Shard("pytest-toolkit", 6, 8),
    Shard("pytest-toolkit", 7, 8),
    Shard("pytest-toolkit", 8, 8),
)
JOBS = tuple(dict.fromkeys(shard.job for shard in SHARDS))


def job_shards(job: str) -> tuple[Shard, ...]:
    """指定ジョブの全分割を返す。未知のジョブ名ではValueErrorを送出する。  pyfltr: allow-comment"""
    found = tuple(shard for shard in SHARDS if shard.job == job)
    if not found:
        raise ValueError(Check.MISTAKE.explain(f"未知のpytestジョブ: {job}"))
    return found


def merge_records(directories: list[pathlib.Path], destination: pathlib.Path) -> None:
    """同じcommitで記録した分割の記録を、分割なしの1つの記録へまとめる。  pyfltr: allow-comment

    分割は`test_durations.json`の所要で試験を配るため、試験を足すと多くの試験が別の分割へ移り、
    分割ごとの記録との照合では移った試験がすべて未記録として選ばれる。まとめた記録で照合して避ける。
    """
    if not directories:
        raise ValueError(Check.MISTAKE.explain("まとめる分割の記録が無い"))
    maps = [json.loads((directory / "map.json").read_text(encoding="utf-8")) for directory in directories]
    first = maps[0]
    keys = ("version", "commit", "python", "snap")
    if any(any(mapping.get(key) != first.get(key) for key in keys) for mapping in maps[1:]):
        raise ValueError(Check.MISTAKE.explain("分割の記録の版・commit・Python・内容の記録が一致しない"))
    index: dict[str, int] = {}
    tests: dict[str, list[int]] = {}
    pkgs: dict[str, str] = {}
    durations: dict[str, float] = {}
    for mapping in maps:
        for node, ids in mapping["tests"].items():
            tests[node] = [index.setdefault(mapping["deps"][i], len(index)) for i in ids]
        pkgs.update(mapping.get("pkgs") or {})
        durations.update(mapping.get("dur") or {})
    deps = sorted(index, key=index.__getitem__)
    boundaries = [json.loads((directory / "boundary.json").read_text(encoding="utf-8")) for directory in directories]
    if any(boundary.get("version") != boundaries[0].get("version") for boundary in boundaries):
        raise ValueError(Check.MISTAKE.explain("分割の記録の届かない子プロセスの記録の版が一致しない"))
    nodes = sorted({node for boundary in boundaries for node in boundary["nodes"]})
    destination.mkdir(parents=True, exist_ok=True)
    merged = {**first, "deps": deps, "tests": tests, "pkgs": pkgs, "dur": durations}
    (destination / "map.json").write_text(json.dumps(merged), encoding="utf-8")
    (destination / "boundary.json").write_text(json.dumps({**boundaries[0], "nodes": nodes}), encoding="utf-8")
    shutil.copyfile(directories[0] / "modes.json", destination / "modes.json")
