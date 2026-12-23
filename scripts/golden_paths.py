"""重要経路の一覧（`scripts/golden_paths.json`）から経路の試験を選び、実行されたかを確かめる。  pyfltr: allow-comment

一覧の各経路は、持ち主のファイルのglob（`owners`）と経路を確かめる試験のpytest node ID（`tests`）を持つ。
`shared`のglobに当たるファイルか一覧そのものを変えたときは全経路、それ以外は持ち主のglobに当たった経路を選ぶ。
選定はCIの影響選択（`scripts/ci_pytest_select.py`）が呼び、ここは別の選定を持たない。

`check-junit`はpytestのJUnit XMLから経路の試験の結果を読み、選んだ経路の試験がskipされたか実行されなかったときに、
経路の識別子と直し方を示して終了1で失敗する。全件の実行では、JUnitに現れた経路の試験のskipを失敗にする。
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
from collections.abc import Iterable

if __package__:
    from .check_rejection import Check
else:
    from check_rejection import Check

LEDGER_PATH = "scripts/golden_paths.json"
_FIX = (
    "直し方: 一覧（scripts/golden_paths.json）の経路の`tests`が実在する試験を指すように直すか、"
    "試験のskipの条件を外してCIのLinuxで実行されるようにする。"
)


@dataclasses.dataclass(frozen=True)
class GoldenPath:
    """一覧の1経路。  pyfltr: allow-comment"""

    identifier: str
    owners: tuple[str, ...]
    tests: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class Ledger:
    """一覧の全体。  pyfltr: allow-comment"""

    shared: tuple[str, ...]
    paths: tuple[GoldenPath, ...]


def load(root: pathlib.Path) -> Ledger | None:
    """一覧を読む。一覧がなければNoneを返す。形式の誤りではValueErrorを送出する。  pyfltr: allow-comment"""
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
            raise ValueError(Check.MISTAKE.explain(f"{LEDGER_PATH}: 経路{identifier}が対応表でない"))
        owners, tests = entry.get("owners"), entry.get("tests")
        if not _strings(owners) or not _strings(tests):
            raise ValueError(
                Check.MISTAKE.explain(f"{LEDGER_PATH}: 経路{identifier}の`owners`と`tests`は空でない文字列の配列にする")
            )
        paths.append(GoldenPath(identifier, tuple(owners), tuple(tests)))
    shared = data.get("shared", [])
    if not isinstance(shared, list) or not all(isinstance(value, str) for value in shared):
        raise ValueError(Check.MISTAKE.explain(f"{LEDGER_PATH}: `shared`は文字列の配列にする"))
    return Ledger(tuple(shared), tuple(paths))


def _strings(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, str) and item for item in value)


def matches(path: str, pattern: str) -> bool:
    """リポジトリルートからの相対パスがglob（`**`を含む）に当たるか。  pyfltr: allow-comment"""
    return _compiled(pattern).fullmatch(path.removeprefix("./")) is not None


@functools.cache
def _compiled(pattern: str) -> re.Pattern[str]:
    # 追跡ファイルとglobの全ての組を調べるため、`PurePosixPath.full_match`と同じ変換を1回だけ行う。  pyfltr: allow-comment
    return re.compile(glob.translate(pattern, recursive=True, include_hidden=True, seps="/"))


def matched_paths(ledger: Ledger, changed: Iterable[str]) -> dict[str, str]:
    """変更ファイルに当たった経路の識別子と理由を返す。  pyfltr: allow-comment"""
    changed = list(changed)
    everything = [path for path in changed if path == LEDGER_PATH or any(matches(path, glob) for glob in ledger.shared)]
    if everything:
        reason = f"一覧か共有のファイルの変更（{everything[0]}）"
        return {golden.identifier: reason for golden in ledger.paths}
    found = {}
    for golden in ledger.paths:
        hit = next((path for path in changed if any(matches(path, glob) for glob in golden.owners)), None)
        if hit is not None:
            found[golden.identifier] = f"持ち主のファイルの変更（{hit}）"
    return found


def spec_matches_node(spec: str, node: str) -> bool:
    """試験の指定（ファイル、クラス、関数のnode ID）が収集したnodeを含むか。  pyfltr: allow-comment"""
    return node == spec or node.startswith((spec + "::", spec + "["))


def spec_file(spec: str) -> str:
    return spec.split("::", 1)[0]


def under(path: str, targets: Iterable[str]) -> bool:
    return any(path == target or path.startswith(target.rstrip("/") + "/") for target in targets)


def spec_files(ledger: Ledger, identifiers: Iterable[str], targets: list[str]) -> list[str]:
    """経路の試験の指定のうち、選定の範囲（targets）にあるファイルを返す。  pyfltr: allow-comment"""
    wanted = set(identifiers)
    files: list[str] = []
    for golden in ledger.paths:
        if golden.identifier in wanted:
            files.extend(f for spec in golden.tests if under(f := spec_file(spec), targets) and f not in files)
    return files


def select(
    ledger: Ledger, reasons: dict[str, str], collected: list[str], spec_collected: list[str], targets: list[str]
) -> tuple[list[str], list[str], list[str]]:
    """選んだ経路の試験のnode、選定の説明、収集できなかった指定の診断を返す。  pyfltr: allow-comment

    `collected`は今回の分割の収集、`spec_collected`は経路の試験のファイルだけを分割なしで収集した結果である。
    分割の収集には他の分割のnodeがないため、収集0件と指定の不在は`spec_collected`で判定する。
    """
    nodes: list[str] = []
    notes: list[str] = []
    missing: list[str] = []
    for golden in ledger.paths:
        if golden.identifier not in reasons:
            continue
        found = [node for node in collected if any(spec_matches_node(spec, node) for spec in golden.tests)]
        nodes.extend(node for node in found if node not in nodes)
        notes.append(f"{golden.identifier}: {reasons[golden.identifier]}、この分割で{len(found)}件")
        for spec in golden.tests:
            if under(spec_file(spec), targets) and not any(spec_matches_node(spec, node) for node in spec_collected):
                missing.append(f"経路{golden.identifier}の試験{spec}を収集できない（収集0件または指定の不在）。{_FIX}")
    return nodes, notes, missing


@dataclasses.dataclass(frozen=True)
class _Case:
    classname: str
    name: str
    skipped: bool


def _cases(junit: pathlib.Path) -> list[_Case]:
    tree = ET.parse(junit)  # noqa: S314  # 自分のpytestが書いたファイルだけを読む  pyfltr: allow-comment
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


def check_junit(ledger: Ledger, junit: pathlib.Path, selected: list[str] | None) -> list[str]:
    """経路の試験が実行されなかった指定の診断を返す。空なら合格。  pyfltr: allow-comment

    `selected`は影響選択が選んだ試験の指定で、nodeか、その下の全件を表すファイル・ディレクトリである。
    与えたときは、選んだ経路の試験がすべてJUnitにあり、skipでないことを求める。
    与えない時（全件の実行）は、JUnitに現れた経路の試験がskipでないことを求める。
    """
    cases = _cases(junit)
    problems = []
    for golden in ledger.paths:
        for spec in golden.tests:
            if selected is not None:
                if not any(spec_matches_node(spec, entry) or under(spec_file(spec), [entry]) for entry in selected):
                    continue
                ran = [case for case in cases if _case_matches(spec, case)]
                if not ran:
                    problems.append(
                        f"経路{golden.identifier}の試験{spec}を選んだがJUnitに結果が無い（実行されなかった）。{_FIX}"
                    )
                    continue
            else:
                ran = [case for case in cases if _case_matches(spec, case)]
            skipped = [case.name for case in ran if case.skipped]
            if skipped:
                problems.append(f"経路{golden.identifier}の試験{spec}がskipされた（{', '.join(skipped)}）。{_FIX}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check-junit", help="経路の試験がJUnit XMLで実行されたか確かめる")
    check.add_argument("junit", type=pathlib.Path, help="pytestのJUnit XML")
    check.add_argument(
        "--selected", type=pathlib.Path, help="影響選択が選んだ試験の指定（node、ファイル、ディレクトリ）の一覧（1行に1件）"
    )
    args = parser.parse_args()
    root = pathlib.Path.cwd()
    try:
        ledger = load(root)
    except ValueError as error:
        print(f"重要経路の一覧を読めない: {error}", file=sys.stderr)
        return 1
    if ledger is None:
        return 0
    selected = None
    if args.selected is not None:
        selected = [line for line in args.selected.read_text(encoding="utf-8").splitlines() if line]
    problems = check_junit(ledger, args.junit, selected)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(Check.MISTAKE, file=sys.stderr)
        return 1
    print(f"重要経路の試験: {len(ledger.paths)}経路の結果を確かめた", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
