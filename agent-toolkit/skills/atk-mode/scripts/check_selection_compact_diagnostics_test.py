# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
import copy
import io
import itertools
import json
import sys
from typing import Any
from unittest.mock import Mock

import pytest
import selection_compact
import yaml
from agent_toolkit._atk.wi.listing import selection_snapshot
from agent_toolkit._testing.selection_check_support import _awi, _dispatch
from agent_toolkit._testing.selection_check_support import fixture_env as fixture_env
from selection_check_inputs import CHECK_INPUTS, Call, CheckRun

_WI = "20261204-045937-007.md"
_SECOND = "20261204-045937-008.md"
_LANE = "lane-01"
_START = "着手前に必要なレーン"
_SELF = "自分のレーン"
_FAULTS = {
    "unknown-section": (("未知の区分",), True, "判断入力は選定・必要なレーン順序・公開待ちだけ"),
    "selection-shape": (("選定",), {}, "判断入力の選定はWIごとの写像の列にする"),
    "order-shape": (("レーン順序",), {}, "レーン順序は列で指定する"),
    "waiting-shape": (("公開待ち",), [], "公開待ちは後続WIから"),
    "waiting-first": (("公開待ち", "first.md"), [], "first.md: 公開待ちには元WIの未成立の依存先だけ"),
    "waiting-second": (("公開待ち", _SECOND), ["missing.md"], f"{_SECOND}: 公開待ちには元WIの未成立の依存先だけ"),
    "order-unknown": (("レーン順序", 0, "未知欄"), True, "レーン順序1件目: 未知欄"),
    "order-deps": (("レーン順序", 0, _START), "lane-02", "重複のない文字列の列ではない"),
    "order-lane": (("レーン順序", 0, "レーン"), [], "レーン順序1件目: レーン"),
    "order-row": (("レーン順序", 0), "lane-01", "レーン順序1件目: レーンと着手前に必要なレーンの写像"),
    "order-self": (("レーン順序", 0, _START), [_SELF], "自身を先行レーンには指定できない"),
    "order-missing": (("レーン順序", 0, _START), ["lane-77"], "開始依存が選定にない"),
    "order-assignment": (("レーン順序", 0, "レーン"), "lane-76", "割当のレーンを指定する: lane-76"),
    "wi-row": (("選定", 0), _WI, "判断はWIごとの写像で指定する"),
    "wi-name": (("選定", 0, "WI"), [], "候補範囲・レーン割当・重複を確認する"),
    "wi-freshness": (("選定", 0, "鮮度"), {}, "鮮度は候補原本から得る"),
    "wi-assignment": (("選定", 0, "レーン"), [], "レーン割当を文字列で指定する"),
    "wi-unknown": (("選定", 0, "未知欄"), True, f"{_WI}: 未知の欄: 未知欄"),
    "wi-metadata": (("選定", 0, "再開位置"), [], "`再開位置`が文字列ではない"),
    "wi-scope": (("選定", 2), {"WI": "missing.md", "レーン": _LANE}, "候補範囲・レーン割当・重複を確認する"),
    "wi-coverage": (("選定", 1), None, "着手できる候補に割当がない"),
    "wi-bound": (("選定", 1, "レーン"), "lane-02", "レーン数が上限を超える"),
    "wi-prerequisites": (("候補", _SECOND, "prerequisites"), [_WI], "未完の先行WI"),
    "wi-urgent": (("候補", _SECOND, "priority"), "urgent", "urgentをlane-01の通常WIより先に置く"),
    "candidate-uniqueness": (("候補", "重複"), True, "対象系統の候補に同じWIが複数ある"),
    "urgent-facts": (("候補", _WI, "priority"), "urgent", "urgentに優先の根拠が無い"),
    "order-graph": (("レーン順序", 1), {"レーン": "lane-02", _START: [_LANE]}, "開始依存の統合順が循環する"),
}

_CHECK_CASES = CHECK_INPUTS
_OVERLAYS = {
    "wi-prerequisites": ((("選定", 1, "レーン"), "lane-02"),),
    "wi-urgent": (
        (("選定", 1, "レーン"), _LANE),
        (("候補", _WI, "priority"), "normal"),
        (("候補", _SECOND, "priority_reason"), "試験用の優先理由"),
    ),
    "urgent-facts": ((("候補", _WI, "priority_reason"), ""),),
    "order-graph": (
        (("選定", 1, "レーン"), "lane-02"),
        (("レーン順序", 0, "レーン"), _LANE),
        (("レーン順序", 0, _START), ["lane-02"]),
    ),
}
_ALLOCATION_UNREADABLE = {"割当レーン", "既存・追加・移管元のレーン", "レーンの割当と状態・移管元"}
_WI_UNREADABLE = {"WI名と割当"}
_UNREADABLE = {
    "order-lane": {"順序行のレーン"},
    "selection-shape": _ALLOCATION_UNREADABLE | _WI_UNREADABLE,
    "wi-row": _ALLOCATION_UNREADABLE | _WI_UNREADABLE,
    "wi-assignment": _ALLOCATION_UNREADABLE | _WI_UNREADABLE,
    "wi-name": _WI_UNREADABLE | {"レーンの割当と状態・移管元"},
    "waiting-shape": {"候補原本と公開待ち"},
    "waiting-first": {"候補原本と公開待ち"},
    "waiting-second": {"候補原本と公開待ち"},
    "candidate-uniqueness": {"候補原本と公開待ち"},
}


def _mutations(fault):
    path, value, _expected = _FAULTS[fault]
    return ((path, value), *_OVERLAYS.get(fault, ()))


def _compatible(first, second):
    a, av = first
    b, bv = second
    if a == b:
        return av == bv or (a[-1] == _START and isinstance(av, list) and isinstance(bv, list))
    return a[: len(b)] != b and b[: len(a)] != a


def _independent_pairs():
    for first, second in itertools.combinations(_CHECK_CASES, 2):
        if all(_compatible(a, b) for a, b in itertools.product(_mutations(first.key), _mutations(second.key))):
            yield first.key, second.key


def _judgments(faults):
    document: dict[str, Any] = {
        "選定": [{"WI": name, "レーン": _LANE} for name in (_WI, _SECOND)],
        "レーン順序": [{"レーン": _LANE}],
        "公開待ち": {},
    }
    for path, value in itertools.chain.from_iterable(map(_mutations, faults)):
        if path[0] == "候補":
            continue
        cursor: Any = document
        for key in path[:-1]:
            cursor = cursor[key]
        if path[-1] == _START and isinstance(value, list):
            cursor.setdefault(path[-1], []).extend(value)
        elif isinstance(cursor, list) and path[-1] == len(cursor):
            cursor.append(copy.deepcopy(value))
        else:
            cursor[path[-1]] = copy.deepcopy(value)
    orders = document["レーン順序"]
    if isinstance(orders, list) and isinstance(orders[0], dict):
        row = orders[0]
        depends = row.get(_START)
        if isinstance(depends, list) and _SELF in depends:
            row[_START] = [value if value != _SELF else row["レーン"] or _LANE for value in depends]
    if isinstance(document["選定"], list) and "wi-coverage" in faults:
        del document["選定"][1]
    return document


@pytest.mark.parametrize(
    ("definition", "unavailable"),
    [(check, field) for check in CHECK_INPUTS for field in (*check.reads, None)],
    ids=lambda value: getattr(value, "key", value) or "readable",
)
def test_the_registered_input_decides_execution_or_explained_skip(definition, unavailable):
    run = CheckRun()
    validator = Mock(return_value="模擬した不備")
    missing = () if unavailable is None else (unavailable,)
    diagnostics = run.evaluate({definition.key: [Call(validator, missing)]})
    (result,) = run.results
    assert result.key == definition.key
    if unavailable is None:
        validator.assert_called_once_with()
        assert result.executed and diagnostics == ["模擬した不備"]
    else:
        validator.assert_not_called()
        assert not result.executed
        assert diagnostics == [f"検査を省略（{definition.label}）: {unavailable}を読めない"]


@pytest.mark.parametrize(
    "faults",
    [(), *((check.key,) for check in _CHECK_CASES), *_independent_pairs()],
    ids=lambda names: "+".join(names) or "normal",
)
def test_independent_compact_judgment_diagnostics_are_accumulated(env, tmp_path, monkeypatch, capsys, faults):
    repo, notes = env
    existing = tmp_path / "existing.yaml"
    existing.write_text("選定: []\nレーン順序: []\nレーン上限の候補数: 0\n", encoding="utf-8")
    for name in (_WI, _SECOND):
        _awi(notes, name, "試験用WI", state="inbox")
    candidate = tmp_path / "candidates.jsonl"
    rows = selection_snapshot(notes, repo).candidate_records()
    for path, value in itertools.chain.from_iterable(map(_mutations, faults)):
        if path[0] == "候補" and len(path) == 3:
            next(row for row in rows if row["filename"] == path[1])[path[2]] = value
    if "candidate-uniqueness" in faults:
        rows.append(dict(rows[0]))
    candidate.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    output = tmp_path / "merged.yaml"
    before = existing.read_bytes(), candidate.read_bytes()
    judgments = _judgments(faults)
    monkeypatch.setattr(sys, "stdin", io.StringIO(yaml.safe_dump(judgments, allow_unicode=True)))
    runs: list[CheckRun] = []

    def capture_run() -> CheckRun:
        run = CheckRun()
        runs.append(run)
        return run

    monkeypatch.setattr(selection_compact, "CheckRun", capture_run)
    code = _dispatch(
        str(existing), "--merge", "-", "--candidate-file", str(candidate), "--output", str(output), "--work-dir", str(repo)
    )
    assert (existing.read_bytes(), candidate.read_bytes()) == before
    errors = capsys.readouterr().err
    keys = {check.key for check in _CHECK_CASES}
    complete = [run for run in runs if run.completed == keys]
    assert len(complete) == 1
    for check in _CHECK_CASES:
        results = [result for result in complete[0].results if result.key == check.key]
        assert results, check.key
        for result in results:
            if not result.executed:
                (diagnostic,) = result.diagnostics
                assert diagnostic in errors and check.label in diagnostic and "を読めない" in diagnostic
    if faults:
        assert code == 2 and not output.exists(), errors
        unavailable = set().union(*(_UNREADABLE.get(fault, set()) for fault in faults))
        for fault in faults:
            check = next(check for check in _CHECK_CASES if check.key == fault)
            if unavailable.intersection(check.reads):
                assert any("検査を省略" in line and check.label in line for line in errors.splitlines()), errors
            elif fault in {"wi-metadata", "wi-unknown"}:
                assert _FAULTS[fault][2].split(": ")[-1] in errors, errors
            else:
                assert _FAULTS[fault][2] in errors, errors
        if "wi-coverage" not in faults:
            assert "着手できる候補に割当がない" not in errors
    else:
        assert code == 0 and output.exists(), errors
        assert yaml.safe_load(output.read_bytes())["選定"][0]["WI"] == _WI


__all__ = ["fixture_env"]
