import argparse
import json
import math
import xml.etree.ElementTree as ET
from pathlib import Path

from check_rejection import Check


def read_durations(paths: list[Path]) -> dict[str, float]:
    if len(paths) not in {9, 10, 11} or len({path.resolve() for path in paths}) != len(paths):
        raise ValueError(Check.MISTAKE.explain("toolkitの8本とブラウザーE2Eの1〜3本を重複なしで指定してください"))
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


def main() -> int:
    parser = argparse.ArgumentParser(description="toolkitとブラウザーE2EのJUnitから1秒以上の試験所要記録を生成する")
    parser.add_argument("junit", nargs="+", type=Path, help="同じ成功runのtoolkitとブラウザーE2Eの全JUnit XML")
    parser.add_argument("--output", required=True, type=Path, help="所要記録JSONの保存先")
    args = parser.parse_args()
    try:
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
