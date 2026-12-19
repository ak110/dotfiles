"""review table validationの契約を検証する。"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import review_table as table
from agent_toolkit._common import next_action
from agent_toolkit._review.review_table_format import response_content
from agent_toolkit._testing import review_bodies
from agent_toolkit._testing.review_table_support import _TRACK, _isolated_home, repair_decision

__all__ = ["_isolated_home"]


def test_add_requires_round(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "review.tsv"
    table.init(path)
    with pytest.raises(ValueError, match="先頭4列は空にできない"):
        table.add(path, "", _TRACK, "module.py:10", "指摘")


@pytest.mark.parametrize(
    ("cells", "match", "guide"),
    [
        (("R1", _TRACK, "位置", "指摘", "詳細", "内容", ""), "ラウンドが1以上の整数ではない", None),
        (("1", "invalid", "位置", "指摘", "詳細", "内容", ""), "trackが正規値ではない", "trackの正規値集合"),
        (("1", _TRACK, "位置", "指摘", "詳細", "", ""), "未応答", "atk review-table respond <PATH> --row-id 1"),
    ],
    ids=["round", "track", "unanswered"],
)
def test_validate_rejects_invalid_rows(tmp_path: pathlib.Path, cells: tuple[str, ...], match: str, guide: str | None) -> None:
    path = tmp_path / "review.tsv"
    path.write_text(
        "\t".join(json.dumps(value, ensure_ascii=False) for value in cells) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=match) as exc_info:
        table.validate(path)
    if guide is not None:
        assert isinstance(exc_info.value, next_action.ActionableError)
        assert guide in exc_info.value.next_action


def test_row_id_diagnostic_guides_response(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "positions.exec-review.tsv"
    rows = [
        ["1", _TRACK, "first", "対応済み", "詳細", "修正した", ""],
        ["1", _TRACK, "second", "未対応", "仕様", "", ""],
    ]
    path.write_text("\n" + "\n\n".join("\t".join(json.dumps(cell) for cell in row) for row in rows) + "\n", encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["review-table", "validate", str(path)], home=tmp_path)
    assert result.value.code == 1
    error = capsys.readouterr().err
    assert "row-id 2が未応答" in error
    assert "--row-id 2" in error
    with pytest.raises(SystemExit) as result:
        atk.main(["review-table", "show", str(path), "--format=jsonl"], home=tmp_path)
    assert result.value.code == 0
    assert [json.loads(line)["row-id"] for line in capsys.readouterr().out.splitlines()] == [1, 2]
    response = tmp_path / "response.md"
    response.write_text("修正した", encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["review-table", "respond", str(path), "--row-id=2", f"--response-file={response}"], home=tmp_path)
    assert result.value.code == 0
    with pytest.raises(SystemExit) as result:
        atk.main(["review-table", "validate", str(path)], home=tmp_path)
    assert result.value.code == 0


@pytest.mark.parametrize(
    ("cells", "reason"),
    [
        (["1", _TRACK], "列数が7ではない"),
        (["1", _TRACK, "位置", None, "詳細", "", ""], "列番号 4がJSON文字列ではない"),
        (["1", _TRACK, "位置", 7, "詳細", "", ""], "列番号 4が文字列ではない"),
    ],
)
def test_syntax_diagnostic_identifies_physical_line(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], cells: list[object], reason: str
) -> None:
    path = tmp_path / "syntax.exec-review.tsv"
    line = "\t".join("broken" if cell is None else json.dumps(cell) for cell in cells)
    path.write_text("\n\n" + line + "\n", encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["review-table", "show", str(path)], home=tmp_path)
    assert result.value.code == 1
    error = capsys.readouterr().err
    assert "物理行番号 3" in error
    assert reason in error
    assert "row-id 3" not in error


@pytest.mark.parametrize(
    ("column", "value", "reason"),
    [(0, "", "先頭4列"), (0, "R2", "ラウンド"), (1, "invalid", "track"), (4, "重大", "level")],
)
def test_invalid_row_diagnostic_uses_show_identifier(tmp_path: pathlib.Path, column: int, value: str, reason: str) -> None:
    path = tmp_path / "invalid.exec-review.tsv"
    row = ["1", _TRACK, "位置", "指摘", "詳細", "対応済み", ""]
    row[column] = value
    path.write_text("\n" + "\t".join(json.dumps(cell) for cell in row) + "\n", encoding="utf-8")
    with pytest.raises(next_action.ActionableError) as error:
        table.validate(path)
    assert "row-id 1" in error.value.reason
    assert reason in error.value.reason


def test_invalid_column_count_has_recovery_guidance_for_all_mutations(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "review.tsv"
    cells = ("1", _TRACK, "旧重大度", "位置", "指摘", "詳細", "", "", "")
    path.write_text(
        "\t".join(json.dumps(value, ensure_ascii=False) for value in cells) + "\n",
        encoding="utf-8",
    )
    for operation in (
        lambda: table.validate(path, require_responses=False),
        lambda: table.add(path, "1", _TRACK, "位置2", "追加"),
        lambda: table.respond(path, "1", _TRACK, "位置", "指摘", review_bodies.response_body("修正"), ""),
    ):
        before = path.read_text(encoding="utf-8")
        with pytest.raises(next_action.ActionableError) as exc_info:
            operation()
        message = exc_info.value.message
        assert path.read_text(encoding="utf-8") == before
        assert "期待列数は7" in message


@pytest.mark.parametrize(
    ("option", "body", "column"),
    [
        ("--response-file", "修正した", 5),
        ("--response-file", review_bodies.response_body("修正した"), 5),
        ("--no-response-reason-file", "既存契約を維持する", 6),
        ("--no-response-reason-file", review_bodies.reason_body("README.md:10の既存契約"), 6),
    ],
)
def test_respond_accepts_concise_and_labeled_bodies(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], option: str, body: str, column: int
) -> None:
    path = tmp_path / "review.tsv"
    table.add(path, "1", _TRACK, "位置", "指摘")
    body_file = tmp_path / "body.md"
    body_file.write_text(body, encoding="utf-8")
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["review-table", "respond", str(path), "--row-id=1", f"{option}={body_file}"], home=tmp_path)

    assert exc_info.value.code == 0
    assert capsys.readouterr().out.startswith("成功: ")
    row = [json.loads(cell) for cell in path.read_text(encoding="utf-8").splitlines()[0].split("\t")]
    assert response_content(row[column]) == body
    assert row[11 - column] == ""


def test_respond_does_not_require_similar_review_sidecar_file(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "review.tsv"
    table.add(path, "1", _TRACK, "位置", "指摘")
    table.record_decision(path, 1, repair_decision())

    assert table.respond(path, "", "", "", "", review_bodies.response_body("修正した", similar=2), "", row_id=1) == 0
    assert not (tmp_path / "review.similar-review.md").exists()
