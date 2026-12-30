import argparse
import json
import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from check_rejection import Check

_SHARD_NAME = re.compile(r"(?P<job>.+)-junit-(?P<index>\d+)-of-(?P<count>\d+)")
_FILE_JOBS = {"pytest-toolkit", "pytest-root", "browser-e2e", "pytest-windows"}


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


def _file_seconds(paths: list[Path]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for nodeid, value in read_durations(paths).items():
        path = nodeid.partition("::")[0]
        totals[path] = totals.get(path, 0.0) + value
    return {path: round(value, 1) for path, value in totals.items() if value >= 2.0}


def _write_record(output: Path, record: dict[str, dict[str, float]]) -> None:
    try:
        output.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    except OSError as error:
        raise ValueError(f"所要記録を保存できません: {output}: {error}") from error


def _write_long(output: Path, paths: list[Path]) -> int:
    windows = [path for path in paths if path.stem.startswith("pytest-windows-")]
    record = {
        platform: {nodeid: value for nodeid, value in read_durations(found).items() if value >= 5.0}
        for platform, found in (("linux", [path for path in paths if path not in windows]), ("windows", windows))
    }
    _write_record(output, record)
    print(f"入力{len(paths)}本、保存: Linux {len(record['linux'])}件、Windows {len(record['windows'])}件（5秒以上）")
    return 0


def _write_files(output: Path, paths: list[Path]) -> int:
    windows = [path for path in paths if path.stem.startswith("pytest-windows-")]
    linux = [path for path in paths if path not in windows]
    record = {"linux": _file_seconds(linux), "windows": _file_seconds(windows)}
    _write_record(output, record)
    print(f"入力{len(paths)}本、保存: Linux {len(record['linux'])}ファイル、Windows {len(record['windows'])}ファイル")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="CIの分割のJUnitから試験の所要の記録を生成する")
    parser.add_argument("junit", nargs="+", type=Path, help="同じ成功runの、対象のジョブの全分割のJUnit XML")
    parser.add_argument("--output", type=Path, help="1秒以上の試験ごとの記録の保存先。toolkitとブラウザーE2Eだけを入力にする")
    parser.add_argument("--files-output", type=Path, help="分割に使う試験ファイルごとの記録の保存先。Windowsも入力にする")
    parser.add_argument("--long-output", type=Path, help="先に始める長い試験の記録の保存先。Windowsと性能の比較も入力にする")
    args = parser.parse_args()
    if sum(output is not None for output in (args.output, args.files_output, args.long_output)) != 1:
        parser.error("--output・--files-output・--long-outputのどれか1つを指定してください")
    try:
        jobs = shard_jobs(args.junit)
        if args.long_output is not None:
            if not jobs >= _FILE_JOBS | {"perf-controls"}:
                raise ValueError(Check.MISTAKE.explain("Linuxの全ジョブ、性能の比較、Windowsを合わせて指定してください"))
            return _write_long(args.long_output, args.junit)
        if args.files_output is not None:
            if not jobs >= _FILE_JOBS:
                raise ValueError(Check.MISTAKE.explain("Linuxの全ジョブとWindowsの全分割を合わせて指定してください"))
            return _write_files(args.files_output, args.junit)
        if jobs != {"pytest-toolkit", "browser-e2e"}:
            raise ValueError(Check.MISTAKE.explain("--outputにはtoolkitとブラウザーE2Eの全分割を指定してください"))
        durations = read_durations(args.junit)
        recorded = {nodeid: value for nodeid, value in durations.items() if value >= 1.0}
    except ValueError as error:
        parser.error(str(error))
    try:
        args.output.write_text(json.dumps(recorded, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    except OSError as error:
        parser.error(f"所要記録を保存できません: {args.output}: {error}")
    print(f"入力{len(args.junit)}本: {len(durations)}件、保存: {len(recorded)}件（1秒以上）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
