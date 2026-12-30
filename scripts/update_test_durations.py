import argparse
import json
import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from check_rejection import Check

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
    return {path: round(value, 1) for path, value in totals.items() if value >= 2.0}


def _record(paths: list[Path]) -> dict[str, dict[str, float]]:
    if shard_jobs(paths) != {"pytest-toolkit", "pytest-root", "browser-e2e", "perf-controls", "pytest-windows"}:
        raise ValueError(Check.MISTAKE.explain("Linuxの全ジョブ、性能の比較、Windowsを合わせて指定してください"))
    groups: dict[str, list[Path]] = {"short": [], "root": [], "perf": [], "windows": []}
    for path in paths:
        job = path.stem.partition("-junit-")[0]
        group = {"pytest-root": "root", "perf-controls": "perf", "pytest-windows": "windows"}.get(job, "short")
        groups[group].append(path)
    linux = read_durations(sorted(groups["short"]))
    short = {nodeid: value for nodeid, value in linux.items() if value >= 1.0}
    root = read_durations(sorted(groups["root"]))
    perf = read_durations(sorted(groups["perf"]))
    if repeated := (linux.keys() & root.keys()) | (linux.keys() & perf.keys()) | (root.keys() & perf.keys()):
        raise ValueError(Check.MISTAKE.explain(f"試験が重複しています: {min(repeated)}"))
    windows = read_durations(sorted(groups["windows"]))
    return {
        "short": short,
        "linux_extra": {nodeid: value for nodeid, value in (root | perf).items() if value >= 5.0},
        "windows": {nodeid: value for nodeid, value in windows.items() if value >= 5.0},
        "linux_files": _file_seconds(linux | root),
        "windows_files": _file_seconds(windows),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="CIの分割のJUnitから試験の所要の記録を生成する")
    parser.add_argument("junit", nargs="+", type=Path, help="同じ成功runの、対象のジョブの全分割のJUnit XML")
    parser.add_argument("--output", required=True, type=Path, help="試験と試験ファイルの所要記録の保存先")
    args = parser.parse_args()
    try:
        record = _record(args.junit)
        args.output.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    except ValueError as error:
        parser.error(str(error))
    except OSError as error:
        parser.error(f"所要記録を保存できません: {args.output}: {error}")
    print(f"入力{len(args.junit)}本、保存: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
