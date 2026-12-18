"""review table parserの契約を検証する。"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys

import markdown_it
import pytest

from agent_toolkit import atk
from agent_toolkit._atk import review_table as table
from agent_toolkit._atk import review_table_cli
from agent_toolkit._common import next_action
from agent_toolkit._testing.review_table_support import (
    _CLI_ACCEPTED_CASES,
    _TRACK,
    _assert_guides_series_head_name,
    _invoke_table_operation,
    _isolated_home,
    _parser,
)

__all__ = ["_isolated_home"]


@pytest.mark.parametrize("operation", ("validate", "show", "add", "respond"))
@pytest.mark.parametrize(
    "target_kind",
    (
        pytest.param("fifo", marks=pytest.mark.skipif(os.name != "posix", reason="FIFOはPOSIX固有")),
        "directory",
    ),
)
def test_non_regular_file_input_is_rejected_with_the_expected_input_form(
    tmp_path: pathlib.Path,
    operation: str,
    target_kind: str,
) -> None:
    path = tmp_path / "sample.plan-review.tsv"
    if target_kind == "fifo":
        if sys.platform == "win32":
            pytest.skip("FIFOはPOSIX固有")
        os.mkfifo(path)
    else:
        path.mkdir()

    with pytest.raises(next_action.ActionableError) as exc_info:
        _invoke_table_operation(operation, path)

    assert exc_info.value.reason == f"レビュー指摘管理表を読み込めない: {path}: 通常ファイルではない"
    assert ".exec-review.tsv" in exc_info.value.next_action
    assert "標準入力" in exc_info.value.next_action


@pytest.mark.parametrize("operation", ("validate", "show"))
def test_missing_path_is_rejected_with_the_expected_input_form(tmp_path: pathlib.Path, operation: str) -> None:
    path = tmp_path / "sample.plan-review.tsv"

    with pytest.raises(next_action.ActionableError) as exc_info:
        _invoke_table_operation(operation, path)

    assert exc_info.value.reason == f"レビュー指摘管理表を読み込めない: {path}: 存在しない"
    assert ".exec-review.tsv" in exc_info.value.next_action
    assert "標準入力" in exc_info.value.next_action


def test_missing_review_table_guides_series_head_name(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing.exec-review.tsv"

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["review-table", "show", str(missing)], home=tmp_path)

    assert exc_info.value.code != 0
    error = capsys.readouterr().err
    _assert_guides_series_head_name(next(line for line in error.splitlines() if line.startswith("次の操作: ")))


def test_missing_path_stays_creatable_by_init_and_appendable_by_add(tmp_path: pathlib.Path) -> None:
    created = tmp_path / "created.plan-review.tsv"
    assert table.init(created) == 0
    assert created.is_file()

    appended = tmp_path / "appended.plan-review.tsv"
    assert table.add(appended, "1", _TRACK, "位置", "指摘") == 0
    assert table.validate(appended, require_responses=False) == 0


@pytest.mark.parametrize("name", ("legacy.plan-review.tsv", f"dlg-{'a' * 40}.exec-review.tsv"))
def test_dispatch_rejects_removed_review_write_paths(tmp_path: pathlib.Path, name: str) -> None:
    args = argparse.Namespace(review_table_subcommand="init", path=str(tmp_path / name))

    with pytest.raises(ValueError, match="旧形式のレビュー指摘管理表は読み取り専用"):
        review_table_cli.dispatch(args)


@pytest.mark.parametrize("track", ("plan-review", "implementation-review", "plan-conformance", "independent"))
def test_dispatch_rejects_writing_table_with_legacy_track(tmp_path: pathlib.Path, track: str) -> None:
    path = tmp_path / "sample.exec-review.tsv"
    row = ["1", track, "場所", "指摘", "詳細", "", "", ""]
    path.write_text("\t".join(json.dumps(value, ensure_ascii=False) for value in row) + "\n", encoding="utf-8")
    original = path.read_bytes()
    args = argparse.Namespace(review_table_subcommand="respond", path=str(path))

    with pytest.raises(ValueError, match="旧review typeは読み取り専用"):
        review_table_cli.dispatch(args)

    assert path.read_bytes() == original


@pytest.mark.parametrize("directory", ["plans", "wi-processing-lists"])
def test_cli_rejects_writes_under_saved_plans_root(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    directory: str,
) -> None:
    private_notes = tmp_path / "private-notes"
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(private_notes))
    saved_dir = private_notes / directory / "2026" / "09"
    saved_dir.mkdir(parents=True)
    saved = saved_dir / "28-example-1a2b.exec-review.tsv"
    assert table.add(saved, "1", _TRACK, "sample.py:1", "保存済みの指摘") == 0
    original = saved.read_bytes()
    missing = saved_dir / "28-other-3c4d.exec-review.tsv"
    location_file = tmp_path / "location.txt"
    location_file.write_text("sample.py:2", encoding="utf-8")
    issue_file = tmp_path / "issue.md"
    issue_file.write_text("追加の指摘", encoding="utf-8")
    response_file = tmp_path / "response.md"
    response_file.write_text("対応した", encoding="utf-8")
    capsys.readouterr()

    for argv, checkout in (
        (["init", str(missing)], "28-other-3c4d.md"),
        (
            ["add", str(saved), "--round=1", f"--track={_TRACK}", "--level=詳細"]
            + [f"--location-file={location_file}", f"--issue-file={issue_file}"],
            "28-example-1a2b.md",
        ),
        (["respond", str(saved), "--row-id=1", f"--response-file={response_file}"], "28-example-1a2b.md"),
    ):
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["review-table", *argv], home=tmp_path)
        assert exc_info.value.code == 1
        error = capsys.readouterr().err
        assert str(saved_dir / checkout) in error
        assert "atk wi-processing-lists checkout" in error
        assert "atk wi-processing-lists commit" in error

    assert saved.read_bytes() == original
    assert not missing.exists()
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["review-table", "show", str(saved)], home=tmp_path)
    assert exc_info.value.code == 0
    assert "保存済みの指摘" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    (
        ["review-table", "add", "review.tsv", "--round=1", "--track=invalid", "--level=詳細", "位置", "指摘"],
        ["review-table", "respond", "review.tsv", "--track=invalid", "位置", "指摘", "--response-file=response.txt"],
        ["review-table", "show", "review.tsv", "--track=invalid"],
    ),
)
def test_parser_rejects_invalid_track(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _parser().parse_args(argv)
    assert exc_info.value.code == 2


@pytest.mark.parametrize(("argv", "expected"), _CLI_ACCEPTED_CASES)
def test_skill_documented_review_table_commands_are_accepted(
    argv: list[str],
    expected: dict[str, object],
) -> None:
    args = _parser().parse_args(argv)

    assert vars(args) == expected


@pytest.mark.parametrize(
    "argv",
    (
        ["review-table", "add", "review.tsv", f"--track={_TRACK}", "--level=詳細", "位置", "指摘"],
        ["review-table", "add", "review.tsv", "--round=1", "--level=詳細", "位置", "指摘"],
        ["review-table", "add", "review.tsv", "--round=1", f"--track={_TRACK}", "位置", "指摘"],
        ["review-table", "add", "review.tsv", "--round=1", f"--track={_TRACK}", "--level=重大", "位置", "指摘"],
        [
            "review-table",
            "respond",
            "review.tsv",
            "--round=1",
            f"--track={_TRACK}",
            "--file=response.txt",
        ],
    ),
)
def test_skill_review_table_commands_reject_incomplete_or_unsupported_forms(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _parser().parse_args(argv)
    assert exc_info.value.code == 2


@pytest.mark.parametrize(
    ("sources", "marker", "subcommand"),
    (
        ((("exec-review-reviewer/SKILL.md", "レビュー指摘管理表への登録"),), "`atk review-table add", "add"),
        (
            (
                ("exec-review/references/fix.md", "指摘への採否と応答"),
                ("exec-review/references/fix.md", "修正前の採否"),
                ("exec-review/references/review-record-response.md", None),
            ),
            "`atk review-table respond",
            "respond",
        ),
    ),
)
def test_skill_review_table_options_match_accepted_cli_vectors(
    sources: tuple[tuple[str, str | None], ...],
    marker: str,
    subcommand: str,
) -> None:
    """記録の手順書が書くオプション集合を、CLIの受理ケースの仕様集合へ固定する。"""
    parts = []
    for relative_path, heading in sources:
        part = (pathlib.Path(__file__).parents[2] / "skills" / relative_path).read_text(encoding="utf-8")
        if heading is not None:
            assert f"\n## {heading}\n" in part, (relative_path, heading)
            part = part.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
        parts.append(part)
    text = "\n\n".join(parts)
    assert marker in text

    spans = [
        child.content
        for token in markdown_it.MarkdownIt().parse(text)
        for child in token.children or ()
        if child.type == "code_inline"
        and child.content != f"atk review-table {subcommand} --help"
        and child.content.startswith(("--", f"atk review-table {subcommand} "))
    ]
    documented = {option for span in spans for option in re.findall(r"--[a-z-]+", span)}
    accepted = {
        token.split("=", maxsplit=1)[0]
        for argv, _expected in _CLI_ACCEPTED_CASES
        if argv[1] == subcommand
        for token in argv
        if token.startswith("--")
    }
    assert documented == accepted


@pytest.mark.parametrize(
    "arguments",
    (
        ["review.tsv", "--round=1", f"--track={_TRACK}", "位置", "指摘"],
        ["review.tsv", "--round=1", f"--track={_TRACK}", "--level=重大", "位置", "指摘"],
    ),
)
def test_add_parser_requires_canonical_level(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _parser().parse_args(["review-table", "add", *arguments])
    assert exc_info.value.code == 2


@pytest.mark.parametrize(
    ("subcommand", "arguments", "accepted_options"),
    (
        ("validate", ["review.tsv", "--round", "1"], ("--allow-unanswered", "--for-repair")),
        ("init", ["review.tsv", "--track", "plan-review"], ()),
        (
            "add",
            ["review.tsv", "--round=1", f"--track={_TRACK}", "--level=詳細", "位置", "指摘", "--file", "本文.txt"],
            None,
        ),
        (
            "respond",
            ["review.tsv", "--file", "response.txt", "位置", "指摘"],
            (
                "--decision-file",
                "--issue-file",
                "--location-file",
                "--no-response-reason-file",
                "--response-file",
                "--round",
                "--row-id",
                "--track",
            ),
        ),
        ("show", ["review.tsv", "--all"], ("--field", "--format", "--round", "--row-id", "--track")),
        (
            "add",
            ["review.tsv", "--round=1", f"--track={_TRACK}", "--level=詳細", "位置", "指摘", "余分"],
            None,
        ),
    ),
)
def test_parser_rejects_unsupported_options_with_guidance(
    subcommand: str,
    arguments: list[str],
    accepted_options: tuple[str, ...] | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _parser().parse_args(["review-table", subcommand, *arguments])

    assert exc_info.value.code == 2
    error = capsys.readouterr().err
    assert error.startswith(f"使い方: atk review-table {subcommand}")
    if accepted_options is None:
        assert "余った位置引数: 位置" in error
        assert f"atk review-table {subcommand}が受け取る位置引数はpath" in error
        assert "区切り記号" not in error
    else:
        accepted = "・".join(accepted_options) if accepted_options else "なし"
        assert f"atk review-table {subcommand}が受理するオプションは{accepted}" in error
