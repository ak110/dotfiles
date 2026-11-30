# pylint: disable=useless-import-alias  # pytestのfixtureを登録する。
import hashlib
import json
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._testing.wi_add_support import _cmd_add_args, _patch_cmd_add_operations, _run_public_add
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file

_DRAFT = """# 全レビューで原要求を先に判定する

原文と結果を照合する。

## 反映内容と反映先

- WI・計画・実行・文書・ユーザビリティすべてを対象とする。

## 完成条件

- 原要求を満たさない成果物は詳細判定より先に不合格にする。

## ユーザー指摘の逐語引用

> 全レビューでユーザーの原要求を先に確認して。
"""


def _review_file(tmp_path: pathlib.Path, text: str, defect: str = "none") -> pathlib.Path:
    original = tmp_path / "original.md"
    quote = text.split("> ", 1)[-1]
    original.write_text(quote, encoding="utf-8")
    record: dict[str, object] = {
        "判定": "修正要" if defect == "reject" else "合格",
        "根拠": "WI起票前、計画、実行、文書、ユーザビリティを先頭の判定で覆う",
        "原稿SHA256": hashlib.sha256(text.encode()).hexdigest(),
        "原本": str(original),
        "原本SHA256": hashlib.sha256(quote.encode()).hexdigest(),
        "範囲対応": {
            "全レビュー": {
                "対象集合": "WI、計画、実行、文書、ユーザビリティ",
                "原稿行": 7,
                "根拠": "反映内容が全ての工程を対象にする",
            }
        }
        if defect != "missing_coverage" and "全レビュー" in quote
        else {},
    }
    if defect == "changed_group":
        other = tmp_path / "other.md"
        other.write_text("検収の後に変更して残りのレビューを外した原稿", encoding="utf-8")
        record["分割原稿"] = {str(other): hashlib.sha256("検収時の原稿".encode()).hexdigest()}
    path = tmp_path / "review.json"
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    if defect == "changed_origin":
        original.write_text("別のユーザー要求", encoding="utf-8")
    return path


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    "defect", ["missing", "stale", "reject", "missing_coverage", "changed_origin", "changed_group", "none", "no_scope"]
)
def test_add_warns_about_absent_or_mismatched_draft_review(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
    defect: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    draft = _DRAFT if defect != "no_scope" else _DRAFT.replace("全レビューで", "文書レビューで")
    args = _cmd_add_args(tmp_path, draft, source="test", dry_run=dry_run)
    if defect != "missing":
        review = _review_file(tmp_path, draft if defect != "stale" else draft.replace("原文", "発話", 1), defect)
        args.origin_review = [str(review)]

    valid = defect in {"none", "no_scope"}
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    assert ("原要求の検収が不成立" in capsys.readouterr().err) is not valid
    assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == int(not dry_run)


@pytest.mark.parametrize("dry_run", [True, False])
def test_edit_of_legacy_quoted_draft_warns_about_narrowed_title_without_review(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    saved = _write_awi_file(notes, "legacy.md", body=_DRAFT)
    before = saved.read_bytes()
    narrowed = _DRAFT.replace("全レビューで", "文書レビューで", 1)
    with pytest.raises(SystemExit, match="0"):
        atk.main([*_edit_body_args(tmp_path, saved.name, narrowed), *(["--dry-run"] if dry_run else [])], home=tmp_path)
    assert "原要求の検収が不成立" in capsys.readouterr().err
    assert (saved.read_bytes() == before) is dry_run


@pytest.mark.parametrize("operation", ["add", "edit"])
@pytest.mark.parametrize(
    ("quote", "required_marker"),
    [
        ("設定とか表示を確認して。", None),
        ("設定などを含む入力を確認して。", None),
        ("設定画面みたいな画面を確認して。", None),
        ("どの画面にあるのかも確認して。", None),
        ("設定とか表示を含めて全部確認して。", "全部"),
        ("設定などを含めて全て確認して。", "全て"),
        ("どの画面も確認して。", "どの画面も"),
    ],
)
def test_origin_review_requires_coverage_for_universal_scope_only(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    quote: str,
    required_marker: str | None,
) -> None:
    notes = _setup_notes(tmp_path)
    draft = _DRAFT.split("> ", 1)[0] + f"> {quote}\n"
    review = _review_file(tmp_path, draft, "missing_coverage")
    if operation == "add":
        _patch_cmd_add_operations(monkeypatch)
        args = _cmd_add_args(tmp_path, draft, source="test")
        args.origin_review = [str(review)]
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
        assert list(notes.rglob("*.md"))
    else:
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        saved = _write_awi_file(notes, "legacy.md", body=_DRAFT)
        argv = [*_edit_body_args(tmp_path, saved.name, draft), "--origin-review", str(review)]
        with pytest.raises(SystemExit) as status:
            atk.main(argv, home=tmp_path)
        assert status.value.code == 0
        assert quote in saved.read_text(encoding="utf-8")
    if required_marker is not None:
        assert f"原文の範囲語に対応が無い: {required_marker}\n" in capsys.readouterr().err


_VALID_DETAIL: dict[str, object] = {
    "対象集合": "WI、計画、実行、文書、ユーザビリティ",
    "原稿行": 7,
    "根拠": "反映内容が全ての工程を対象にする",
}


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({}, None),
        ({"原稿行": 15}, None),
        ({"対象集合": None}, "範囲語 '全レビュー' の対象集合が無い"),
        ({"根拠": "  "}, "範囲語 '全レビュー' の根拠が無い"),
        ({"原稿行": None}, "範囲語 '全レビュー' の原稿行が無い"),
        (
            {"対象集合": ["WI", "計画"]},
            "範囲語 '全レビュー' の対象集合は文字列1つで指定する（受け取った型: 配列）",
        ),
        ({"根拠": 1}, "範囲語 '全レビュー' の根拠は文字列1つで指定する（受け取った型: 整数）"),
        ({"原稿行": True}, "範囲語 '全レビュー' の原稿行は整数1つで指定する（受け取った型: 真偽値）"),
        ({"原稿行": [7, 11]}, "範囲語 '全レビュー' の原稿行は整数1つで指定する（受け取った型: 配列）"),
        ({"原稿行": "7"}, "範囲語 '全レビュー' の原稿行は整数1つで指定する（受け取った型: 文字列）"),
        ({"原稿行": 0}, "範囲語 '全レビュー' の原稿行 0 が原稿の範囲外（原稿は15行で、先頭を1として数える）"),
        ({"原稿行": 17}, "範囲語 '全レビュー' の原稿行 17 が原稿の範囲外（原稿は15行で、先頭を1として数える）"),
        ({"原稿行": 2}, "範囲語 '全レビュー' の原稿行 2 が空白だけの行を指す"),
    ],
)
def test_origin_review_reports_coverage_detail_errors_separately(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    override: dict[str, object],
    expected: str | None,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    review = _review_file(tmp_path, _DRAFT)
    record = json.loads(review.read_text(encoding="utf-8"))
    record["範囲対応"] = {"全レビュー": {**_VALID_DETAIL, **override}}
    review.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    args = _cmd_add_args(tmp_path, _DRAFT, source="test", dry_run=True)
    args.origin_review = [str(review)]

    _run_public_add(args, notes, _FIXED_DT, tmp_path)

    err = capsys.readouterr().err
    if expected is None:
        assert "原要求の検収が不成立" not in err
    else:
        assert f"原要求の検収が不成立: {expected}" in err


def test_origin_review_reports_non_dict_coverage_value(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    review = _review_file(tmp_path, _DRAFT)
    record = json.loads(review.read_text(encoding="utf-8"))
    record["範囲対応"] = {"全レビュー": ["WI", "計画"]}
    review.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    args = _cmd_add_args(tmp_path, _DRAFT, source="test", dry_run=True)
    args.origin_review = [str(review)]

    _run_public_add(args, notes, _FIXED_DT, tmp_path)

    assert (
        "範囲語 '全レビュー' の値は対象集合・原稿行・根拠を持つ辞書で指定する（受け取った型: 配列）" in capsys.readouterr().err
    )
