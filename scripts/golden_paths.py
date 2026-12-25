"""主要な流れの一覧（`scripts/golden_paths.json`）を読み、流れの試験がCIでスキップされていないかを確かめる。

一覧のそれぞれの流れは、持ち主のファイルのglob（`owners`）と流れを確かめる試験のpytest node ID（`tests`）を持つ。
複数の流れが使うファイルは`shared`に置く。

`check-junit`はpytestのJUnit XMLから流れの試験の結果を読み、スキップされた試験があれば、
流れの識別子と直し方を示して終了1で失敗する。CIは試験を分割するため、1つのJUnitに現れない試験は問わない。
一覧が指す試験の不在は、`golden_paths_invariant_test.py`が失敗にする。
"""

import argparse
import dataclasses
import functools
import glob
import json
import pathlib
import re
import sys
import xml.etree.ElementTree as ET

if __package__:
    from .check_rejection import Check
else:
    from check_rejection import Check

LEDGER_PATH = "scripts/golden_paths.json"
_FIX = (
    "直し方: 一覧（scripts/golden_paths.json）の流れの`tests`が実在する試験を指すように直すか、"
    "試験のスキップの条件を外してCIのLinuxで実行されるようにする。"
)


@dataclasses.dataclass(frozen=True)
class GoldenPath:
    identifier: str
    owners: tuple[str, ...]
    tests: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class Ledger:
    shared: tuple[str, ...]
    paths: tuple[GoldenPath, ...]


def load(root: pathlib.Path) -> Ledger | None:
    path = root / LEDGER_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("paths"), dict):
        raise ValueError(Check.MISTAKE.explain(f"{LEDGER_PATH}: 最上位に`paths`の対応表が要る"))
    paths = []
    for identifier, entry in data["paths"].items():
        if not isinstance(entry, dict):
            raise ValueError(Check.MISTAKE.explain(f"{LEDGER_PATH}: 流れ{identifier}が対応表でない"))
        owners, tests = entry.get("owners"), entry.get("tests")
        if not _strings(owners) or not _strings(tests):
            raise ValueError(
                Check.MISTAKE.explain(f"{LEDGER_PATH}: 流れ{identifier}の`owners`と`tests`は空でない文字列の配列にする")
            )
        paths.append(GoldenPath(identifier, tuple(owners), tuple(tests)))
    shared = data.get("shared", [])
    if not isinstance(shared, list) or not all(isinstance(value, str) for value in shared):
        raise ValueError(Check.MISTAKE.explain(f"{LEDGER_PATH}: `shared`は文字列の配列にする"))
    return Ledger(tuple(shared), tuple(paths))


def _strings(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, str) and item for item in value)


def matches(path: str, pattern: str) -> bool:
    return _compiled(pattern).fullmatch(path.removeprefix("./")) is not None


@functools.cache
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(glob.translate(pattern, recursive=True, include_hidden=True, seps="/"))


@dataclasses.dataclass(frozen=True)
class _Case:
    classname: str
    name: str
    skipped: bool


def _cases(junit: pathlib.Path) -> list[_Case]:
    tree = ET.parse(junit)  # noqa: S314  # 自分のpytestが書いたファイルだけを読む
    return [
        _Case(case.get("classname", ""), case.get("name", ""), case.find("skipped") is not None)
        for case in tree.iter("testcase")
    ]


def _case_matches(spec: str, case: _Case) -> bool:
    file_part, _, rest = spec.partition("::")
    module = file_part.removesuffix(".py").replace("/", ".")
    parts = rest.split("::") if rest else []
    if not parts:
        return case.classname == module or case.classname.startswith(module + ".")
    *classes, last = parts
    if case.classname == ".".join([module, *classes, last]) or case.classname.startswith(
        ".".join([module, *classes, last]) + "."
    ):
        return True
    return case.classname == ".".join([module, *classes]) and (case.name == last or case.name.startswith(last + "["))


def check_junit(ledger: Ledger, junit: pathlib.Path) -> list[str]:
    cases = _cases(junit)
    problems = []
    for golden in ledger.paths:
        for spec in golden.tests:
            skipped = [case.name for case in cases if case.skipped and _case_matches(spec, case)]
            if skipped:
                problems.append(f"流れ{golden.identifier}の試験{spec}がスキップされた（{', '.join(skipped)}）。{_FIX}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check-junit", help="流れの試験がJUnit XMLでスキップされていないか確かめる")
    check.add_argument("junit", type=pathlib.Path, help="pytestのJUnit XML")
    args = parser.parse_args()
    root = pathlib.Path.cwd()
    try:
        ledger = load(root)
    except ValueError as error:
        print(f"主要な流れの一覧を読めない: {error}", file=sys.stderr)
        return 1
    if ledger is None:
        return 0
    problems = check_junit(ledger, args.junit)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(Check.MISTAKE, file=sys.stderr)
        return 1
    print(f"主要な流れの試験: {len(ledger.paths)}つの流れの結果を確かめた", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
