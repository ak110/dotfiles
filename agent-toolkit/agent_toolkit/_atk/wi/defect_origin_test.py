from __future__ import annotations

import pytest

from agent_toolkit._atk.wi import defect_origin

_A, _B = "20261222-202745-868.md", "20261223-000057-441.md"
_BUG = {"kind": "bug", "source": "implement"}


@pytest.mark.parametrize(
    ("body", "names", "unknown", "found"),
    [
        (f"- 持ち込んだAWI: `{_A}`、`{_B}`\n- 見つかり方: 点検", {_A, _B}, False, {"点検"}),
        (f"- **持ち込んだAWI:** {_A[:-3]}（経路の作り直し）\n見つかり方：ユーザーの指摘", {_A}, False, {"ユーザーの指摘"}),
        (f"- 持ち込んだAWI: 不明\n\n## 処理結果\n\n持ち込んだAWI: `{_A}`", {_A}, False, set()),
        (f"持ち込んだAWI: {_A}\n持ち込んだAWI: {_B}", {_A, _B}, False, set()),
        ("- 持ち込んだAWI: `不明`\n- 見つかり方: 使用中に発生（監視の警告）", set(), True, {"使用中に発生"}),
        ("- 持ち込んだAWI: <AWI名>\n- 見つかり方: ", set(), False, set()),
        (f"原因は`{_A}`である。", set(), False, set()),
        (f"持ち込んだAWI: 不明（`{_A}`より前からある）", set(), True, set()),
        (f"持ち込んだAWI: `不明`（`{_A}`より前からある）\n持ち込んだAWI: {_B}", {_B}, False, set()),
        (f"持ち込んだAWI: 採用した変更の不備ではない（依頼は`{_A}`）", set(), False, set()),
    ],
)
def test_reads_what_the_investigator_wrote(body: str, names: set[str], found: set[str], *, unknown: bool) -> None:
    origin = defect_origin.read(body)
    assert (origin.names, origin.unknown, origin.found) == (names, unknown, found)


@pytest.mark.parametrize(
    ("data", "body", "lacking"),
    [
        (_BUG, "", ("持ち込んだAWI", "見つかり方")),
        (_BUG, f"持ち込んだAWI: {_A}", ("見つかり方",)),
        (_BUG, "持ち込んだAWI: 採用した変更の不備ではない", ()),
        (_BUG, "持ち込んだAWI: 不明\n見つかり方: 点検", ()),
        ({"kind": "feature"}, "", ()),
        ({}, "## 原因分析\n\n原因: 設定", ()),
        ({"kind": "bug", "source": "revert"}, "", ()),
        ({"kind": "bug", "observes": _A}, "", ()),
        ({**_BUG, "merge_branch": "fix/bundle"}, "", ()),
        ({**_BUG, "merge_branch": "handoff/lane"}, f"持ち込んだAWI: {_A}", ("見つかり方",)),
    ],
)
def test_asks_only_for_what_is_missing(data: dict[str, object], body: str, lacking: tuple[str, ...]) -> None:
    gap = defect_origin.gap(data, body)
    assert (gap is None) == (not lacking)
    assert all(key in (gap or "") for key in lacking)


def test_a_conclusion_without_a_defect_keeps_its_meaning_with_an_awi_name() -> None:
    assert defect_origin.read(f"持ち込んだAWI: 採用した変更の不備ではない（依頼は`{_A}`）").not_defect


@pytest.mark.parametrize(
    ("origin", "settling", "asked"),
    [("不明", True, True), ("不明", False, False), (_B, True, False), ("採用した変更の不備ではない", True, False)],
)
def test_asks_to_replace_unknown_when_the_work_is_done(
    capsys: pytest.CaptureFixture[str], origin: str, *, settling: bool, asked: bool
) -> None:
    body = f"## 原因分析\n\n- 持ち込んだAWI: {origin}\n- 見つかり方: 点検\n"
    defect_origin.warn(_A, _BUG, body, settling=settling)
    assert ("`不明`のまま" in capsys.readouterr().err) == asked


def test_waits_for_the_cause_until_the_awi_is_settled(capsys: pytest.CaptureFixture[str]) -> None:
    defect_origin.warn(_A, _BUG, "原因はこれから調べる。")
    assert capsys.readouterr().err == ""
    defect_origin.warn(_A, _BUG, "原因はこれから調べる。", settling=True)
    shown = capsys.readouterr().err
    assert _A in shown and "`持ち込んだAWI: " in shown


@pytest.mark.parametrize(
    ("kind", "analysis", "missing"),
    [
        ("feature", "### 原因分析\n\n- 見つかり方: 点検", "持ち込んだAWI"),
        ("bug", "### 原因分析\n\n- 持ち込んだAWI: 不明", "見つかり方"),
        ("bug", "- **再発防止:** 次回は保存前に検査する。", "持ち込んだAWI・見つかり方"),
        ("feature", "#### 原因分析\n\n- 見つかり方: 点検\n- 持ち込んだAWI: 不明", ""),
        ("bug", "~~~\n### 原因分析\n再発防止: 例\n~~~", ""),
        ("feature", "- 再発防止: 既存手順を参照する。", ""),
    ],
)
def test_warns_about_missing_origin_in_a_draft(
    capsys: pytest.CaptureFixture[str], kind: str, analysis: str, missing: str
) -> None:
    defect_origin.warn(_A, {"kind": kind}, f"## 追記: 保存の失敗\n\n{analysis}\n")
    warning = capsys.readouterr().err
    if missing:
        assert f"不具合のAWIに記入がない: {missing}" in warning
    else:
        assert not warning


@pytest.mark.parametrize("trailing", ["", "- 持ち込んだAWI: 不明\n"])
def test_names_the_problem_that_lacks_the_lines(capsys: pytest.CaptureFixture[str], trailing: str) -> None:
    pair = "- 持ち込んだAWI: 不明\n- 見つかり方: 点検\n"
    first = "## 原因分析\n\n### 保存が止まる ###\n\n- 原因: 期限が短い\n"
    second = "\n### 表示が遅れる\n\n- 原因: 読み直しが多い\n"
    defect_origin.warn(_A, _BUG, first + trailing + second + pair)
    warning = capsys.readouterr().err
    lacking = "見つかり方" if trailing else "持ち込んだAWI・見つかり方"
    assert f"不具合のAWIに記入がない: {lacking}（見出し「保存が止まる」）" in warning
    assert "問題の見出しごとに1組ずつ" in warning and "表示が遅れる" not in warning
    defect_origin.warn(_A, _BUG, first + pair + second + pair)
    assert not capsys.readouterr().err


def test_a_draft_without_headings_is_asked_without_naming_one(capsys: pytest.CaptureFixture[str]) -> None:
    defect_origin.warn(_A, _BUG, "再発防止: 次回は保存前に検査する。\n")
    warning = capsys.readouterr().err
    assert "不具合のAWIに記入がない: 持ち込んだAWI・見つかり方" in warning
    assert "見出し" not in warning
