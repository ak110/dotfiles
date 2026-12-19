import argparse
import json
import pathlib

import pytest
from agent_toolkit._agents_server import launch_requests_materials
from agent_toolkit._atk import run_script
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.quotation_heading import FORMER_QUOTATION_HEADING, QUOTATION_HEADING
from agent_toolkit._plan import review_contract

_NEW = "20261208-100000-001.md"
_APPENDED = "20261208-100000-002.md"
_OLD = "20261208-100000-003.md"
_UWI = "20261208-100000-004.md"
_FRONT = "---\ntype: awi\nsource: session-review\nstate: inbox\ntarget_repo: github.com/ak110/dotfiles\n---\n\n"

_ORIGINALS = {
    _NEW: _FRONT + "# 要求\n\n## 反映内容と反映先\n\n"
    "1. 入力を検査する。\n   - 拒否時は`a | b`の形で理由を示す。\n2. 表を書き出す。\n\n"
    "採らないもの:\n\n- 検査を緩める。\n\n"
    "## 原因分析\n\n- 手でコピーしていた。\n\n"
    "## 完成条件\n\n2. 有効な入力を受理し、\n   折り返した条件も`x | y`を含めて照合する。\n"
    "3. 空の入力は理由を示して拒否する。\n\n- 番号の無い条件は残る最小の番号になる。\n\n"
    "## ユーザー発言の逐語引用\n\n> 起動し直す往復を減らして。\n\n```text\n表は機械で作って\n```\n",
    _APPENDED: _FRONT + "# 要求\n\n## 反映内容と反映先\n\n- 一覧を出す。\n\n"
    "## 完成条件\n\n1. 一覧が出る。\n\n"
    "## 追記（2026-12-08 項目の追加）\n\n### 反映内容と反映先（追加）\n\n- 件数も出す。\n\n"
    "### 完成条件（追加）\n\n2. 件数が出る。\n\n### ユーザー発言の逐語引用（追加）\n\n> 件数も見たい。\n\n"
    "## 追記（2026-12-08 経過）\n\n実装担当が着手した。\n",
    _OLD: "---\ntype: awi\nstate: inbox\n---\n\n# 旧形式\n\n## 適用範囲\n\n対象。\n\n## 完成条件\n\n- 旧形式の条件。\n",
    _UWI: "---\ntype: uwi\nstate: inbox\n---\n\n# 質問\n\n## 完成条件\n\n- 回答がある。\n",
}


def _write_originals(directory: pathlib.Path, names: list[str]) -> pathlib.Path:
    directory.mkdir(exist_ok=True)
    for name in names:
        (directory / name).write_text(_ORIGINALS[name], encoding="utf-8")
    manifest = directory / "originals.json"
    manifest.write_text(json.dumps({name: str(directory / name) for name in names}), encoding="utf-8")
    return manifest


def _run(*args: str) -> int:
    return run_script.dispatch(argparse.Namespace(script_name="review-contract-table", script_args=list(args)))


def _launch_check(names: list[str], manifest: pathlib.Path, contract: pathlib.Path | None) -> None:
    params = {"レビュー基準": "WI", "WI記録": " ".join(names), "開始時のHEAD": "abc1234", "評価用WI原本": str(manifest)}
    if contract is not None:
        params["review_contract"] = str(contract)
    launch_requests_materials._check_exec_review_materials(params)


@pytest.mark.parametrize(
    "names",
    [[_NEW], [_APPENDED], [_NEW, _APPENDED, _OLD, _UWI]],
    ids=["new-form", "appendix", "mixed"],
)
def test_written_table_passes_the_launch_check(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], names: list[str]
) -> None:
    manifest = _write_originals(tmp_path / "originals", names)
    with pytest.raises(ActionableError, match="条件表の実在するファイルの絶対パスが必要") as rejected:
        _launch_check(names, manifest, None)
    assert "atk run-script review-contract-table" in rejected.value.next_action
    contract = tmp_path / "contract.md"

    assert _run(*names, "--originals", str(manifest), "--output", str(contract)) == 0

    written = capsys.readouterr()
    assert f"条件表を書き出した: {contract}" in written.out
    assert "`\\|`と書く" in written.err
    _launch_check(names, manifest, contract)
    rows = review_contract.condition_rows(contract.read_text(encoding="utf-8"))
    originals = {name: _ORIGINALS[name] for name in names}
    review_contract.validate(
        contract.read_text(encoding="utf-8"), review_contract.condition_requirements(originals), originals=originals
    )
    keys = {(row[0], row[1], row[2], row[4]) for row in rows}
    if _NEW in names:
        assert {
            (_NEW, "Q1", "原文照合", "引用1"),
            (_NEW, "Q2", "原文照合", "引用2"),
            (_NEW, "R3", "主要完成状態", "反映内容3"),
            (_NEW, "1", "補足条件", "完成条件1"),
            (_NEW, "2", "補足条件", "完成条件2"),
        } <= keys
        assert any(row[1] == "R3" and row[3].startswith("対象外") for row in rows)
    if _APPENDED in names:
        assert {
            (_APPENDED, "R2", "主要完成状態", "反映内容2"),
            (_APPENDED, "2", "補足条件", "完成条件2"),
            (_APPENDED, "Q1", "原文照合", "引用1"),
            (_APPENDED, "A2", "主要完成状態", "追記2"),
        } <= keys
    if _OLD in names:
        assert (_OLD, "1", "補足条件", "完成条件1") in keys
    assert all(row[0] != _UWI for row in rows)


def test_former_quotation_heading_makes_the_same_table(tmp_path: pathlib.Path) -> None:
    names = [_NEW, _APPENDED]
    tables = []
    for heading in (QUOTATION_HEADING, FORMER_QUOTATION_HEADING):
        manifest = _write_originals(tmp_path / heading, names)
        for name in names:
            path = tmp_path / heading / name
            path.write_text(path.read_text(encoding="utf-8").replace(QUOTATION_HEADING, heading), encoding="utf-8")
        contract = tmp_path / f"{heading}.md"
        assert _run(*names, "--originals", str(manifest), "--output", str(contract)) == 0
        tables.append(contract.read_text(encoding="utf-8"))
    assert tables[0] == tables[1]


def test_hand_copied_table_without_appendix_rows_is_rejected(tmp_path: pathlib.Path) -> None:
    manifest = _write_originals(tmp_path / "originals", [_APPENDED])
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        f"| {_APPENDED} | R1 | 主要完成状態 | 一覧を出す。 | 反映内容1 |\n"
        f"| {_APPENDED} | 1 | 補足条件 | 一覧が出る。 | 完成条件1 |\n",
        encoding="utf-8",
    )
    with pytest.raises(ActionableError, match="追記1"):
        _launch_check([_APPENDED], manifest, contract)


def test_table_is_not_needed_without_new_form_awi(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    names = [_OLD, _UWI]
    manifest = _write_originals(tmp_path / "originals", names)
    contract = tmp_path / "contract.md"

    assert _run(*names, "--originals", str(manifest), "--output", str(contract)) == 0

    assert "条件表は不要" in capsys.readouterr().out
    assert not contract.exists()
    _launch_check(names, manifest, None)


def test_reads_current_queue_by_name(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = tmp_path / "notes"
    (notes / "2026" / "12").mkdir(parents=True)
    (notes / "2026" / "12" / _NEW).write_text(_ORIGINALS[_NEW], encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))

    assert _run(_NEW) == 0

    table = capsys.readouterr().out
    review_contract.validate(
        table,
        review_contract.condition_requirements({_NEW: _ORIGINALS[_NEW]}),
        originals={_NEW: _ORIGINALS[_NEW]},
    )
    assert _run("20261208-100000-009.md") == 1
    assert "AWI本文を取得できない" in capsys.readouterr().err


def test_wi_name_in_place_of_the_table_points_to_the_table_writer(tmp_path: pathlib.Path) -> None:
    """2026-12-08、レーン担当が`review_contract`へWI名を渡して拒否され、条件表を手で組み直した。  pyfltr: allow-comment"""
    manifest = _write_originals(tmp_path / "originals", [_NEW])
    params = {
        "レビュー基準": "WI",
        "WI記録": _NEW,
        "開始時のHEAD": "abc1234",
        "評価用WI原本": str(manifest),
        "review_contract": _NEW,
    }
    with pytest.raises(ActionableError, match="条件表の実在するファイルの絶対パスが必要") as rejected:
        launch_requests_materials._check_exec_review_materials(params)
    assert "atk run-script review-contract-table" in rejected.value.next_action


def test_written_table_and_verdict_cover_leading_paragraphs_in_all_sections(tmp_path: pathlib.Path) -> None:
    original = (
        _FRONT + "# 条件\n\n## 反映内容と反映先\n\n先に扱う反映。\n\n3. 番号のある反映。\n\n残る説明。\n\n"
        "## 完成条件\n\n先に扱う条件。\n\n1. 番号のある条件。\n\n   項目内の補足。\n\n"
        "リスト後の説明。\n\n## 追記: 条件を足す\n\n### 完成条件（追加）\n\n"
        "追記の先頭の条件。\n\n3. 追記の番号付き条件。\n"
    )
    source = tmp_path / _NEW
    source.write_text(original, encoding="utf-8")
    manifest = tmp_path / "originals.json"
    manifest.write_text(json.dumps({_NEW: str(source)}), encoding="utf-8")
    output = tmp_path / "conditions.md"
    assert _run(_NEW, "--originals", str(manifest), "--output", str(output)) == 0
    table = output.read_text(encoding="utf-8")
    rows = review_contract.condition_rows(table)

    assert [(number, content) for _, number, _, content, _ in rows] == [
        ("R1", "先に扱う反映。"),
        ("R3", "番号のある反映。"),
        ("2", "先に扱う条件。"),
        ("1", "番号のある条件。 項目内の補足。"),
        ("4", "追記の先頭の条件。"),
        ("3", "追記の番号付き条件。"),
    ]
    _launch_check([_NEW], manifest, output)
    verdicts = [f"{name} 完成条件{number}: 達成 — 根拠: 隔離試験" for name, number, _, _, _ in rows]
    review_contract.validate_condition_verdict_coverage(table, verdicts, {_NEW})
    with pytest.raises(ValueError, match=rf"不足: {_NEW} 完成条件2"):
        review_contract.validate_condition_verdict_coverage(table, verdicts[:2] + verdicts[3:], {_NEW})
    with pytest.raises(ValueError, match=rf"余分または重複: {_NEW} 完成条件2"):
        review_contract.validate_condition_verdict_coverage(table, verdicts + [verdicts[2]], {_NEW})


def test_legacy_reflection_with_zero_uses_positive_free_source_ids(tmp_path: pathlib.Path) -> None:
    original = (
        _FRONT + "# 条件\n\n## 反映内容と反映先\n\n先に扱う反映。\n\n0. 開始番号が0の反映。\n1. 番号が1の反映。\n\n"
        "## 完成条件\n\n1. 完成する。\n"
    )
    source = tmp_path / _NEW
    source.write_text(original, encoding="utf-8")
    manifest = tmp_path / "originals.json"
    manifest.write_text(json.dumps({_NEW: str(source)}), encoding="utf-8")
    output = tmp_path / "conditions.md"

    assert _run(_NEW, "--originals", str(manifest), "--output", str(output)) == 0
    _launch_check([_NEW], manifest, output)
    table = output.read_text(encoding="utf-8")
    rows = review_contract.condition_rows(table)
    assert [(number, content, source) for _, number, _, content, source in rows if number.startswith("R")] == [
        ("R2", "先に扱う反映。", "反映内容2"),
        ("R3", "開始番号が0の反映。", "反映内容3"),
        ("R1", "番号が1の反映。", "反映内容1"),
    ]
    verdicts = [f"{name} 完成条件{number}: 達成 — 根拠: 隔離試験" for name, number, _, _, _ in rows]
    review_contract.validate_condition_verdict_coverage(table, verdicts, {_NEW})
    with pytest.raises(ValueError, match=rf"余分または重複: {_NEW} 完成条件R0"):
        review_contract.validate_condition_verdict_coverage(
            table, verdicts + [f"{_NEW} 完成条件R0: 達成 — 根拠: 隔離試験"], {_NEW}
        )
