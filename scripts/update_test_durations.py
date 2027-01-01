import argparse
import json
import math
import re
import statistics
import xml.etree.ElementTree as ET
from pathlib import Path

from check_rejection import Check

# 組の割り当て（`file_shards.py`）が記録のないファイルに当てる所要と同じ値。小さくしても組の偏りは減らなかった。
# pyfltr: allow-comment(判断の理由)
_MIN_FILE_SECONDS = 0.5
_SHARD_NAME = re.compile(r"(?P<job>.+)-junit-(?P<index>\d+)-of-(?P<count>\d+)")


def shard_jobs(paths: list[Path]) -> set[str]:
    groups: dict[tuple[str, int], list[int]] = {}
    for path in paths:
        if (match := _SHARD_NAME.fullmatch(path.stem)) is None:
            raise ValueError(Check.MISTAKE.explain(f"分割のJUnitの名前ではありません: {path.name}"))
        groups.setdefault((match["job"], int(match["count"])), []).append(int(match["index"]))
    jobs = {job for job, _ in groups}
    if len(jobs) != len(groups) or any(sorted(found) != list(range(1, count + 1)) for (_, count), found in groups.items()):
        raise ValueError(Check.MISTAKE.explain("各ジョブの全分割のJUnitを重複なしで指定してください"))
    return jobs


def read_durations(paths: list[Path]) -> dict[str, float]:
    durations: dict[str, float] = {}
    for path in paths:
        try:
            root = ET.parse(path).getroot()
        except OSError as error:
            raise ValueError(f"JUnitを読み取れません: {path}: {error}") from error
        except ET.ParseError as error:
            raise ValueError(Check.MISTAKE.explain(f"JUnit XMLが不正です: {path}: {error}")) from error
        cases = list(root.iter("testcase"))
        if root.tag not in {"testsuites", "testsuite"} or not cases:
            raise ValueError(Check.MISTAKE.explain(f"JUnitの試験がありません: {path}"))
        for case in cases:
            if not case.get("classname") and case.find("skipped") is not None:
                continue
            classname = case.get("classname", "").split(".")
            name = case.get("name", "")
            module = next((i for i, part in enumerate(classname) if part.endswith("_test")), None)
            if module is None or not name or any(not part for part in classname):
                raise ValueError(Check.MISTAKE.explain(f"pytestの識別子が不正です: {path}: {case.attrib}"))
            nodeid = "/".join(classname[: module + 1]) + ".py::" + "::".join([*classname[module + 1 :], name])
            try:
                duration = float(case.attrib["time"])
            except (ValueError, KeyError) as error:
                raise ValueError(Check.MISTAKE.explain(f"試験所要が不正です: {nodeid}: {case.get('time')}")) from error
            if not math.isfinite(duration) or duration < 0:
                raise ValueError(Check.MISTAKE.explain(f"試験所要が不正です: {nodeid}: {duration}"))
            if nodeid in durations:
                raise ValueError(Check.MISTAKE.explain(f"試験が重複しています: {nodeid}"))
            if case.find("failure") is not None or case.find("error") is not None:
                raise ValueError(Check.MISTAKE.explain(f"未成功の試験です: {nodeid}"))
            durations[nodeid] = duration
    return durations


def _file_seconds(durations: dict[str, float]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for nodeid, value in durations.items():
        path = nodeid.partition("::")[0]
        totals[path] = totals.get(path, 0.0) + value
    return totals


def _run_seconds(paths: list[Path]) -> dict[str, dict[str, float]]:
    if shard_jobs(paths) != {"pytest-toolkit", "pytest-root", "browser-e2e", "perf-controls", "pytest-windows"}:
        raise ValueError(Check.MISTAKE.explain("Linuxの全ジョブ、性能の比較、Windowsを合わせて指定してください"))
    groups: dict[str, list[Path]] = {"short": [], "root": [], "perf": [], "windows": []}
    for path in paths:
        job = path.stem.partition("-junit-")[0]
        group = {"pytest-root": "root", "perf-controls": "perf", "pytest-windows": "windows"}.get(job, "short")
        groups[group].append(path)
    linux = read_durations(sorted(groups["short"]))
    root = read_durations(sorted(groups["root"]))
    perf = read_durations(sorted(groups["perf"]))
    if repeated := (linux.keys() & root.keys()) | (linux.keys() & perf.keys()) | (root.keys() & perf.keys()):
        raise ValueError(Check.MISTAKE.explain(f"試験が重複しています: {min(repeated)}"))
    windows = read_durations(sorted(groups["windows"]))
    return {
        "short": linux,
        "linux_extra": root | perf,
        "windows": windows,
        "linux_files": _file_seconds(linux | root),
        "windows_files": _file_seconds(windows),
    }


def _medians(runs: list[dict[str, float]], minimum: float, digits: int) -> dict[str, float]:
    """同じ試験でも実行環境の速さで所要が1.3〜1.5倍揺れるため、1回分では揺れをそのまま重みにする。
    pyfltr: allow-comment(判断の理由)
    """
    names = {name for run in runs for name in run}
    medians = {name: statistics.median([run[name] for run in runs if name in run]) for name in names}
    return {name: round(value, digits) for name, value in medians.items() if value >= minimum}


def _record(directories: list[Path]) -> dict[str, dict[str, float]]:
    runs = [_run_seconds(sorted(directory.rglob("*-junit-*-of-*.xml"))) for directory in directories]
    limits = {"short": (1.0, 3), "linux_extra": (5.0, 3), "windows": (5.0, 3)}
    limits |= dict.fromkeys(("linux_files", "windows_files"), (_MIN_FILE_SECONDS, 1))
    return {key: _medians([run[key] for run in runs], *limit) for key, limit in limits.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description="複数回のCIの分割のJUnitから、試験の所要の中央値の記録を生成する")
    parser.add_argument("runs", nargs="+", type=Path, help="成功したrunごとに、JUnitの成果物をまとめて取得したディレクトリ")
    parser.add_argument("--output", required=True, type=Path, help="試験と試験ファイルの所要記録の保存先")
    args = parser.parse_args()
    try:
        record = _record(args.runs)
        args.output.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    except ValueError as error:
        parser.error(str(error))
    except OSError as error:
        parser.error(f"所要記録を保存できません: {args.output}: {error}")
    print(f"入力{len(args.runs)}回分、保存: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
