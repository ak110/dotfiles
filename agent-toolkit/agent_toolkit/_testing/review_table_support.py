from __future__ import annotations

import argparse
import pathlib

import pytest

from agent_toolkit._atk import review_table as table
from agent_toolkit._atk import review_table_cli
from agent_toolkit._testing import review_bodies

_TRACK = "exec-review"

_COMPAT_TRACK = "implementation-review"

_ADD_NAMESPACE_DEFAULTS = {
    "command": "review-table",
    "review_table_subcommand": "add",
    "_help_parser": None,
    "path": "review.tsv",
    "round": "1",
    "track": _TRACK,
    "level": "実装",
    "location_file": None,
    "issue_file": None,
    "items_file": None,
}

_RESPOND_NAMESPACE_DEFAULTS = {
    "command": "review-table",
    "review_table_subcommand": "respond",
    "_help_parser": None,
    "path": "review.tsv",
    "row_id": None,
    "round": "1",
    "track": _TRACK,
    "location_file": None,
    "issue_file": None,
    "response_file": None,
    "no_response_reason_file": None,
    "decision_file": None,
}

_CLI_ACCEPTED_CASES = (
    (
        ["review-table", "add", "review.tsv", "--round=1", f"--track={_TRACK}", "--items-file=items.json"],
        {**_ADD_NAMESPACE_DEFAULTS, "level": None, "items_file": "items.json"},
    ),
    (
        ["review-table", "respond", "review.tsv", "--row-id=1", "--response-file=response.txt"],
        {**_RESPOND_NAMESPACE_DEFAULTS, "row_id": 1, "round": None, "track": None, "response_file": "response.txt"},
    ),
    (
        ["review-table", "respond", "review.tsv", "--row-id=1", "--decision-file=decision.txt"],
        {**_RESPOND_NAMESPACE_DEFAULTS, "row_id": 1, "round": None, "track": None, "decision_file": "decision.txt"},
    ),
    (
        [
            "review-table",
            "add",
            "review.tsv",
            "--round=1",
            f"--track={_TRACK}",
            "--level=詳細",
            "--location-file=location.txt",
            "--issue-file=issue.txt",
        ],
        {
            **_ADD_NAMESPACE_DEFAULTS,
            "level": "詳細",
            "location_file": "location.txt",
            "issue_file": "issue.txt",
        },
    ),
    (
        [
            "review-table",
            "respond",
            "review.tsv",
            "--round=1",
            f"--track={_TRACK}",
            "--response-file=response.txt",
        ],
        {**_RESPOND_NAMESPACE_DEFAULTS, "response_file": "response.txt"},
    ),
    (
        [
            "review-table",
            "respond",
            "review.tsv",
            "--round=1",
            f"--track={_TRACK}",
            "--location-file=location.txt",
            "--issue-file=issue.txt",
            "--response-file=response.txt",
        ],
        {
            **_RESPOND_NAMESPACE_DEFAULTS,
            "location_file": "location.txt",
            "issue_file": "issue.txt",
            "response_file": "response.txt",
        },
    ),
    (
        [
            "review-table",
            "respond",
            "review.tsv",
            "--round=1",
            f"--track={_TRACK}",
            "--no-response-reason-file=reason.txt",
        ],
        {
            **_RESPOND_NAMESPACE_DEFAULTS,
            "no_response_reason_file": "reason.txt",
        },
    ),
)


@pytest.fixture(name="isolated_home", autouse=True)
def _isolated_home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """ロック格納先の解決に使うホームをテスト専用ディレクトリへ向ける。

    `pathlib.Path.home`はPOSIXで`HOME`、Windowsで`USERPROFILE`と`HOMEDRIVE`・`HOMEPATH`を
    参照するため、実行OSにかかわらず全てを差し替える。
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)
    return home


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="atk")
    subcommands = parser.add_subparsers(dest="command")
    review_table_cli.build_parser(subcommands)
    return parser


def repair_decision(
    disposition: str = "採用", *, preceding_row: int | None = None, scope: str = "元の要件・完成条件の未達"
) -> str:
    related = f"行{preceding_row}" if preceding_row is not None else "なし"
    basis = (
        f"採否: {disposition}\n判定対象: {scope}\n発生条件と頻度: 合成条件で1回\n"
        f"最大の影響: 要求を満たせない\n処置量: 分岐を1か所直す\n比較の根拠: 誤った分岐だけに限定\n同一論点の前回行: {related}"
    )
    if preceding_row is None:
        return basis
    return basis + (
        "\n維持: 再試行を足す\n縮小: 一つの分岐にする\n置換: 入力を整理する\n保つ要求: 正常時に同じ結果\n方式の結論: 縮小"
    )


def _invoke_table_operation(operation: str, path: pathlib.Path) -> int:
    return {
        "validate": lambda: table.validate(path),
        "show": lambda: table.show(path),
        "add": lambda: table.add(path, "1", _TRACK, "位置", "指摘"),
        "respond": lambda: table.respond(path, "1", _TRACK, "位置", "指摘", review_bodies.response_body("修正"), ""),
    }[operation]()


_SERIES_HEAD = "修正系列の開始時のHEAD"

"""表の名前の識別子の呼称。

`agent-toolkit:process-wi/references/process-wi-ci-fix.md`がこの呼称で表を名付け、
`retired_terms_invariant_test.py`が撤去した旧呼称の置き換え先として記録する。
"""


def _assert_guides_series_head_name(text: str) -> None:
    assert f"ci-<{_SERIES_HEAD}" in text
    assert "原因commit" not in text


_RESPONSE_WITHOUT_SEARCH = review_bodies.response_body("修正した").replace("類似見直し完了件数: 3\n", "")
