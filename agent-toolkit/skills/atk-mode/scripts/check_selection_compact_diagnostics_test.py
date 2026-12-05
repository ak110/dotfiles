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
_THIRD = "20261204-045937-009.md"
_FOURTH = "20261204-045937-010.md"
_UNASSIGNED = "20261204-045937-011.md"
_WIS = (_WI, _SECOND, _THIRD, _FOURTH)
_LANE = "lane-01"
_START = "着手前に必要なレーン"
_SELF = "自分のレーン"
_FAULTS = {
    "unknown-section": (("未知の区分",), True, "判断入力は選定・必要なレーン順序・公開待ちだけ"),
    "selection-shape": (("選定",), {}, "判断入力の選定はWIごとの写像の列にする"),
    "order-shape": (("レーン順序",), {}, "レーン順序は列で指定する"),
    "waiting-shape": (("公開待ち",), [], "公開待ちは後続WIから"),
    "waiting-first": (("公開待ち", "first.md"), ["missing.md"], "first.md: 公開待ちには元WIの未成立の依存先だけ"),
    "waiting-first:syntax": (("公開待ち", _FOURTH), {}, f"{_FOURTH}: 公開待ちには元WIの未成立の依存先だけ"),
    "waiting-second": (("公開待ち", _SECOND), ["missing.md"], f"{_SECOND}: 公開待ちには元WIの未成立の依存先だけ"),
    "order-unknown": (("レーン順序", 0, "未知欄"), True, "未知欄: 未知欄"),
    "order-deps": (("レーン順序", 0, _START), [_LANE, _LANE], "重複のない文字列の列ではない"),
    "order-deps:syntax": (("レーン順序", 0, _START), "lane-02", "重複のない文字列の列ではない"),
    "order-lane": (("レーン順序", "重複"), {"レーン": _LANE}, "レーン順序のレーンが重複している"),
    "order-lane:syntax": (("レーン順序", 0, "レーン"), [], "レーン順序1件目: レーン"),
    "order-row": (("レーン順序", 0), _LANE, "レーン順序1件目: レーンと着手前に必要なレーンの写像"),
    "order-self": (("レーン順序", 0, _START), [_SELF], "自身を先行レーンには指定できない"),
    "order-missing": (("レーン順序", 0, _START), ["lane-77"], "開始依存が選定にない"),
    "order-assignment": (("レーン順序", "対象外"), {"レーン": "lane-76"}, "割当のレーンを指定する: lane-76"),
    "wi-row": (("選定", 0), _WI, "判断はWIごとの写像で指定する"),
    "wi-name": (("選定", "重複"), {"WI": _THIRD, "レーン": _LANE}, f"{_THIRD}: 候補範囲・レーン割当・重複を確認する"),
    "wi-name:syntax": (("選定", 0, "WI"), [], "候補範囲・レーン割当・重複を確認する"),
    "wi-freshness": (("選定", 0, "鮮度"), {}, "鮮度は候補原本から得る"),
    "wi-assignment": (("選定", 0, "レーン"), [], "レーン割当を文字列で指定する"),
    "wi-unknown": (("選定", 0, "未知欄"), True, "未知の欄: 未知欄"),
    "wi-metadata": (("選定", 0, "統合状態"), "未定義", "統合状態は未統合か統合済みを指定する"),
    "wi-metadata:syntax": (("選定", 0, "再開位置"), [], "`再開位置`が文字列ではない"),
    "wi-scope": (("選定", "対象外"), {"WI": "missing.md", "レーン": _LANE}, "missing.md: 候補範囲・レーン割当・重複を確認する"),
    "wi-coverage": (("候補", "割当不足"), True, f"{_UNASSIGNED}: 着手できる候補に割当がない"),
    "wi-bound": (("選定", 1, "レーン"), "lane-02", "レーン数が上限を超える"),
    "wi-prerequisites": (("候補", _SECOND, "prerequisites"), [_WI], "未完の先行WI"),
    "wi-urgent": (("候補", _THIRD, "priority"), "urgent", "urgentをlane-01の通常WIより先に置く"),
    "candidate-uniqueness": (("候補", "重複"), True, "対象系統の候補に同じWIが複数ある"),
    "urgent-facts": (("候補", _FOURTH, "priority"), "urgent", "urgentに優先の根拠が無い"),
    "order-graph": (("レーン順序", "循環"), {"レーン": "lane-02", _START: [_LANE]}, "開始依存の統合順が循環する"),
}

_OVERLAYS = {
    "order-lane": ((("レーン順序", "重複の対照"), {"レーン": _LANE}),),
    "wi-prerequisites": ((("選定", 1, "レーン"), "lane-02"),),
    "wi-urgent": ((("候補", _THIRD, "priority_reason"), "試験用の優先理由"),),
    "urgent-facts": ((("候補", _FOURTH, "priority_reason"), ""),),
    "order-graph": (
        (("選定", 1, "レーン"), "lane-02"),
        (("レーン順序", 0, _START), ["lane-02"]),
    ),
}
_ALLOCATION_UNREADABLE = {"割当レーン", "既存・追加・移管元のレーン", "レーンの割当と状態・移管元"}
_WI_UNREADABLE = {"WI名と割当"}
_ORDER_ROW = {"レーン順序の行", "順序行のレーン", "開始依存の文字列列", "開始依存の列と順序行のレーン"}
_UNREADABLE = {
    "order-lane:syntax": {"順序行のレーン", "開始依存の列と順序行のレーン"},
    "order-deps:syntax": {"開始依存の文字列列", "開始依存の列と順序行のレーン"},
    "selection-shape": _ALLOCATION_UNREADABLE | _WI_UNREADABLE | {"選定の列"},
    "wi-row": _ALLOCATION_UNREADABLE | _WI_UNREADABLE | {"選定の行", "WI名"},
    "wi-assignment": _ALLOCATION_UNREADABLE | _WI_UNREADABLE,
    "wi-name:syntax": _WI_UNREADABLE | {"レーンの割当と状態・移管元", "WI名"},
    "order-shape": {"レーン順序の列", "開始依存の列と順序行のレーン"},
    "order-row": _ORDER_ROW,
    "waiting-shape": {"公開待ちの写像", "候補原本と公開待ち"},
    "waiting-first:syntax": {"公開待ちの依存列", "候補原本と公開待ち"},
    "wi-metadata:syntax": set(),
}
_CHECK_CASES = tuple(fault for check in CHECK_INPUTS for fault in _FAULTS if fault.split(":")[0] == check.key)
_MEANING_FAULTS = tuple(fault for fault in _CHECK_CASES if fault not in _UNREADABLE)


def _mutations(fault):
    path, value, _expected = _FAULTS[fault]
    return ((path, value), *_OVERLAYS.get(fault, ()))


def _compatible(first, second):
    a, av = first
    b, bv = second
    if a == b:
        return av == bv or (a[-1] == _START and isinstance(av, list) and isinstance(bv, list))
    return a[: len(b)] != b and b[: len(a)] != a


def _independent_groups():
    """意味の不備を全て同時に入れた入力と、読めない形の不備ごとに両立する不備を全て足した入力を作る。"""
    yield _MEANING_FAULTS
    unreadable = [fault for fault in _CHECK_CASES if fault in _UNREADABLE]
    for index, first in enumerate(unreadable):
        group = [first]
        for other in (*unreadable[index + 1 :], *_MEANING_FAULTS):
            if all(_compatible(a, b) for member in group for a, b in itertools.product(_mutations(member), _mutations(other))):
                group.append(other)
        if len(group) > 1:
            yield tuple(group)


def _judgments(faults):
    document: dict[str, Any] = {
        "選定": [{"WI": name, "レーン": _LANE} for name in _WIS],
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
        elif isinstance(cursor, list) and isinstance(path[-1], str):
            cursor.append(copy.deepcopy(value))
        else:
            cursor[path[-1]] = copy.deepcopy(value)
    orders = document["レーン順序"]
    if isinstance(orders, list) and isinstance(orders[0], dict):
        row = orders[0]
        depends = row.get(_START)
        if isinstance(depends, list) and _SELF in depends:
            row[_START] = [value if value != _SELF else row["レーン"] or _LANE for value in depends]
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
    [(), *((fault,) for fault in _CHECK_CASES), *_independent_groups()],
    ids=lambda names: (names[0] + f"+{len(names) - 1}more" if len(names) > 1 else names[0]) if names else "normal",
)
def test_independent_compact_judgment_diagnostics_are_accumulated(env, tmp_path, monkeypatch, capsys, faults):
    repo, notes = env
    existing = tmp_path / "existing.yaml"
    existing.write_text("選定: []\nレーン順序: []\nレーン上限の候補数: 0\n", encoding="utf-8")
    names = (*_WIS, _UNASSIGNED) if "wi-coverage" in faults else _WIS
    for name in names:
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
    keys = {check.key for check in CHECK_INPUTS}
    complete = [run for run in runs if run.completed == keys]
    assert len(complete) == 1
    unreadable = set().union(*(_UNREADABLE.get(fault, set()) for fault in faults))
    for check in CHECK_INPUTS:
        results = [result for result in complete[0].results if result.key == check.key]
        assert results, check.key
        for result in results:
            if not result.executed:
                (diagnostic,) = result.diagnostics
                assert diagnostic in errors and check.label in diagnostic and "を読めない" in diagnostic
                assert result.missing and set(result.missing) <= unreadable
    if faults:
        assert code == 2 and not output.exists(), errors
        if not unreadable:
            assert "検査を省略" not in errors
        for fault in faults:
            key = fault.split(":")[0]
            matching = [result for result in complete[0].results if result.key == key]
            if not any(result.executed for result in matching):
                assert unreadable
            else:
                assert any(
                    result.executed and any(_FAULTS[fault][2] in diagnostic for diagnostic in result.diagnostics)
                    for result in matching
                ), errors
        if "wi-coverage" not in faults:
            assert "着手できる候補に割当がない" not in errors
    else:
        assert code == 0 and output.exists(), errors
        assert yaml.safe_load(output.read_bytes())["選定"][0]["WI"] == _WI


def test_recognized_wait_dependency_remains_effective_when_the_same_row_also_has_an_unknown_one():
    names = [f"20261204-045937-{index:03d}.md" for index in range(1, 12)]
    *selected, waiting = names
    blocker = "20261204-045938-001.md"
    candidates = [{"filename": name, "staleness": {}, "depends_on": [blocker] if name == waiting else []} for name in names]
    decisions = [{"WI": name, "レーン": "lane-01" if index == 0 else "lane-02"} for index, name in enumerate(selected)]
    with pytest.raises(ValueError, match="N=10、上限B=1、実レーン数=2") as error:
        selection_compact.compact_selection(
            {"選定": decisions, "公開待ち": {waiting: [blocker, "missing.md"]}},
            candidates,
        )
    assert f"{waiting}: 公開待ちには元WIの未成立の依存先だけ" in str(error.value)
    assert "検査を省略" not in str(error.value)


__all__ = ["fixture_env"]
