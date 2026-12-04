# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
import copy
import io
import itertools
import json
import sys
from typing import Any

import pytest
import yaml
from agent_toolkit._atk.wi.listing import selection_snapshot
from agent_toolkit._testing.selection_check_support import _awi, _dispatch
from agent_toolkit._testing.selection_check_support import fixture_env as fixture_env

_WI = "20261204-045937-007.md"
_LANE = "lane-01"
_FAULTS = {
    "unknown-section": (("未知の区分",), True, "判断入力は選定・必要なレーン順序・公開待ちだけ"),
    "selection-shape": (("選定",), {}, "判断入力の選定はWIごとの写像の列にする"),
    "order-shape": (("レーン順序",), {}, "レーン順序は列で指定する"),
    "waiting-shape": (("公開待ち",), [], "公開待ちは後続WIから"),
    "waiting-first": (("公開待ち", "first.md"), [], "first.md: 公開待ちには元WIの未成立の依存先だけ"),
    "waiting-second": (("公開待ち", "second.md"), [], "second.md: 公開待ちには元WIの未成立の依存先だけ"),
    "order-unknown": (("レーン順序", 0, "未知欄"), True, "レーン順序1件目: 未知欄"),
    "order-deps": (("レーン順序", 0, "着手前に必要なレーン"), "lane-02", "重複のない文字列の列ではない"),
    "order-lane": (("レーン順序", 0, "レーン"), [], "レーン順序1件目: レーン"),
    "wi-freshness": (("選定", 0, "鮮度"), {}, "鮮度は候補原本から得る"),
    "wi-assignment": (("選定", 0, "レーン"), [], "レーン割当を文字列で指定する"),
    "wi-unknown": (("選定", 0, "未知欄"), True, f"{_WI}: 未知の欄: 未知欄"),
}


def _independent_pairs():
    for first, second in itertools.combinations(_FAULTS, 2):
        a, b = _FAULTS[first][0], _FAULTS[second][0]
        if a[: len(b)] != b and b[: len(a)] != a:
            yield first, second


def _judgments(faults):
    document = {"選定": [{"WI": _WI, "レーン": _LANE}], "レーン順序": [{"レーン": _LANE}], "公開待ち": {}}
    for fault in faults:
        path, value, _ = _FAULTS[fault]
        cursor: Any = document
        for key in path[:-1]:
            cursor = cursor[key]
        cursor[path[-1]] = copy.deepcopy(value)
    return document


@pytest.mark.parametrize(
    "faults",
    [(), *((name,) for name in _FAULTS), *_independent_pairs()],
    ids=lambda names: "+".join(names) or "normal",
)
def test_independent_compact_judgment_diagnostics_are_accumulated(env, tmp_path, monkeypatch, capsys, faults):
    repo, notes = env
    existing = tmp_path / "existing.yaml"
    existing.write_text("選定: []\nレーン順序: []\nレーン上限の候補数: 0\n", encoding="utf-8")
    _awi(notes, _WI, "試験用WI", state="inbox")
    candidate = tmp_path / "candidates.jsonl"
    candidate.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in selection_snapshot(notes, repo).candidate_records()),
        encoding="utf-8",
    )
    output = tmp_path / "merged.yaml"
    before = existing.read_bytes(), candidate.read_bytes()
    judgments = _judgments(faults)
    monkeypatch.setattr(sys, "stdin", io.StringIO(yaml.safe_dump(judgments, allow_unicode=True)))
    code = _dispatch(
        str(existing), "--merge", "-", "--candidate-file", str(candidate), "--output", str(output), "--work-dir", str(repo)
    )
    assert (existing.read_bytes(), candidate.read_bytes()) == before
    errors = capsys.readouterr().err
    if faults:
        assert code == 2 and not output.exists(), errors
        assert all(_FAULTS[name][2] in errors for name in faults), errors
        assert "着手できる候補に割当がない" not in errors
    else:
        assert code == 0 and output.exists(), errors
        assert yaml.safe_load(output.read_bytes())["選定"][0]["WI"] == _WI


__all__ = ["fixture_env"]
