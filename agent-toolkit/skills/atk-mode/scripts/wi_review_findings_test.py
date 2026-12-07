from __future__ import annotations

import datetime
import json
import os
import pathlib
from typing import Any

import pytest
from agent_toolkit._agents_server import wait_summary
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.session_evidence_support import write_jsonl
from wi_review_findings import NO_FINDINGS, lane_findings, summarize_findings
from wi_stage_costs_records import table_names
from wi_stage_costs_test import (
    LANE,
    READER,
    SUCCESSOR,
    SUPERVISOR,
    WI_1,
    WI_2,
    _homes,
    _register,
    _rollout,
    _run,
    _said,
    _started,
    _usage,
)

assert _homes
SIMILAR = "10000000-0000-4000-8000-000000000010"
PERIOD = ("--since", "2026-12-05T00:00:00+00:00", "--until", "2026-12-07T00:00:00+00:00")
PLAN_TABLE = "06-0100_process-wi_レーン01.exec-review.tsv"
MENTIONED_TABLE = "06-0200_process-wi_レーン01-ab12.exec-review.tsv"
OUTSIDE_TABLE = "wi-abc1234-20261206-000000-009.exec-review.tsv"
UNKNOWN_TABLE = "06-0300_process-wi_不明.exec-review.tsv"
REFERENCED_TABLE = "05-1200_process-wi_参照のみ.exec-review.tsv"
EARLIER_TABLE = f"wi-def5678-{WI_2.removesuffix('.md')}.exec-review.tsv"


def _row(number: int, issue: str, response: str = "") -> list[str]:
    return [str(number), "exec-review", "a.py:1", issue, "実装", "修正", response]


def _table(path: pathlib.Path, rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n" for row in rows), encoding="utf-8"
    )


def _commit(repo: pathlib.Path, time: str) -> None:
    git_repository.commit_all(repo, "試験データ", env={**os.environ, "GIT_AUTHOR_DATE": time, "GIT_COMMITTER_DATE": time})


def _notes(tmp_path: pathlib.Path) -> pathlib.Path:
    repo = git_repository.init_repository(tmp_path / "notes")
    month = repo / "plans" / "2026" / "12"
    _table(month / EARLIER_TABLE, [_row(1, "初回1")])
    _commit(repo, "2026-12-04T12:00:00+00:00")
    _table(month / REFERENCED_TABLE, [_row(1, "別のレーンの指摘")])
    _commit(repo, "2026-12-05T12:00:00+00:00")
    _table(
        month / PLAN_TABLE,
        [
            _row(1, "初回2"),
            _row(1, "初回3"),
            _row(2, "区分: 前回の見落とし\n見落とし"),
            _row(2, "区分: 修正に起因\n修正の副作用"),
            ["3", "exec-review", "担当の記録: 統合先の追随", "両親と競合の記録", "実装", "", ""],
        ],
    )
    (month / PLAN_TABLE.replace(".exec-review.tsv", ".md")).write_text(
        f"---\nlaunch_route: process-wi\nrelated_wis:\n  - {WI_1}\n---\n\n# 計画\n", encoding="utf-8"
    )
    _table(month / MENTIONED_TABLE, [])
    _table(month / OUTSIDE_TABLE, [_row(1, "別の作業")])
    _table(month / UNKNOWN_TABLE, [])
    _commit(repo, "2026-12-06T01:00:00+00:00")
    return repo


def _receipts(root: pathlib.Path) -> None:
    start = datetime.datetime(2026, 12, 6, 2, tzinfo=datetime.UTC)
    sequence = 0

    def item(kind: str, **payload: Any) -> dict[str, Any]:
        nonlocal sequence
        sequence += 1
        return {
            "type": "event_msg",
            "timestamp": (start + datetime.timedelta(seconds=sequence)).isoformat(),
            "payload": {"type": "item_completed", "item": {"type": kind, "id": str(sequence), **payload}},
        }

    def start_call(session: str, role: str) -> dict[str, Any]:
        arguments = {"subagent_md_path": role}
        return item(
            "McpToolCall",
            server="agents_server",
            tool="start",
            arguments=arguments,
            result={"structuredContent": {"session_id": session}},
        )

    def wait(session: str, label: str, body: str) -> dict[str, Any]:
        output = (
            f"{wait_summary.TERMINAL_LINE_PREFIX}session_id={session} label={label} status=completed\n"
            f"{wait_summary.WAIT_BODY_START_PREFIX}{session}\n{body}\n{wait_summary.WAIT_BODY_END_PREFIX}{session}\n"
        )
        return item(
            "CommandExecution", command=["/bin/bash", "-lc", "/runtime/atk agents wait"], aggregated_output=output, exit_code=0
        )

    write_jsonl(
        root / "lane.jsonl",
        [
            start_call(READER, "reader-fit-review"),
            wait(READER, "reader-fit-review", "状態: completed\n未解決の指摘数: 2\n- 成果物: /docs/a.md"),
            wait(READER, "reader-fit-review", "状態: completed\n未解決の指摘数: 0\n- 成果物: /docs/a.md"),
            start_call(SIMILAR, "similar-review"),
            wait(SIMILAR, "similar-review", "状態: completed\n分類結果: 該当1"),
        ],
    )


def test_period_links_tables_to_lane_rounds_and_counts_unlinked_tables(
    homes: dict[str, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """一覧と同名の表はWIで、一覧の無い表は会話の名前で、直接実装の表は名前の先頭WIでレーンへ結ぶ。  pyfltr: allow-comment

    期間より前に保存した表も結ぶが、結べなかった表は期間内の表だけを数える。
    会話に名前があっても、レーンの起動より前に保存した表は他のレーンの表として結ばない。
    """
    _rollout(
        homes["codex"],
        LANE,
        [
            _started("2026-12-06T01:00:00Z"),
            _said(
                "2026-12-06T01:00:01Z", f"管理表は plans/2026/12/{MENTIONED_TABLE} に保存した。前例は{REFERENCED_TABLE}を参照"
            ),
            _usage("2026-12-06T01:00:10Z", 100, 101),
        ],
    )
    notes = _notes(tmp_path)
    result = _run(homes, capsys, "period", *PERIOD, "--private-notes", str(notes))
    assert result["exec_review_tables"] == {
        "candidates": 5,
        "linked": {"wi": 1, "mention": 1},
        "unlinked": {"会話にあるレーンの稼働期間外": 1, "WIのレーンが母集団に無い": 1, "WIを読めずレーンの会話にも無い": 1},
        "unlinked_by_naming": {"plan": 2, "direct": 1},
        "unlinked_samples": [REFERENCED_TABLE, UNKNOWN_TABLE, OUTSIDE_TABLE],
        "unreadable": 0,
        "without_history": 0,
    }
    lane = result["lanes"][0]
    assert lane["wis"] == [WI_1, WI_2]
    assert sorted(lane["exec_review_tables"]) == sorted([PLAN_TABLE, MENTIONED_TABLE, EARLIER_TABLE])
    assert lane["exec_review_findings_by_round"] == {
        "1": {"初回の指摘": 3},
        "2": {"前回の見落とし": 1, "修正に起因": 1},
    }
    findings = result["modes"]["llm-orchestrator"]["exec_review_findings"]
    assert findings["linked_lanes"] == 1
    assert findings["later_rounds_linked"] == {"rounds": 1, "total_tokens": 34, "non_cache_tokens": 34}
    first = findings["categories"]["初回の指摘"]
    assert (first["findings"], first["generated_rounds"], first["total_tokens"], first["share_of_later_rounds"]) == (
        3,
        1,
        34,
        1.0,
    )
    missed = findings["categories"]["前回の見落とし"]
    assert (missed["findings"], missed["generated_rounds"], missed["total_tokens"]) == (1, 0, 0)


def test_period_lists_self_review_findings_with_cost_and_input_tokens(
    homes: dict[str, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _register(homes["state"], SIMILAR, task_role="similar-review.subagent.md", launcher_session_id=SUCCESSOR)
    _rollout(homes["codex"], SIMILAR, [_started("2026-12-06T02:10:00Z"), _usage("2026-12-06T02:10:10Z", 40, 41)])
    _receipts(tmp_path / "records")
    result = _run(homes, capsys, "period", *PERIOD, "--self-reviews", "--record-root", str(tmp_path / "records"))
    reviews = result["modes"]["llm-orchestrator"]["self_reviews"]
    reader = reviews["reader-fit-review"]
    assert (reader["sessions"], reader["returns"], reader["returns_with_count"]) == (1, 2, 2)
    assert (reader["first_return_findings"], reader["all_return_findings"], reader["first_return_zero"]) == (2, 2, 0)
    assert (reader["total_tokens"], reader["input_tokens_with_cache"], reader["non_cache_tokens_per_first_finding"]) == (
        8,
        7,
        4,
    )
    assert (reader["sessions_with_count"], reader["counted_non_cache_tokens"]) == (1, 8)
    similar = reviews["similar-review"]
    assert (similar["returns"], similar["returns_without_count"], similar["first_return_findings"]) == (1, 1, 0)
    assert (similar["total_tokens"], similar["input_tokens_with_cache"]) == (41, 40)
    assert (similar["sessions_with_count"], similar["non_cache_tokens_per_first_finding"]) == (0, None)
    assert SUPERVISOR not in reviews


def test_lane_findings_splits_later_rounds_by_previous_round_categories() -> None:
    """round kの消費をround k-1の区分へ件数の比で配り、指摘の無いround k-1は別の区分にする。  pyfltr: allow-comment"""

    class _Table:
        def __init__(self, rows: list[list[str]]) -> None:
            self.path = pathlib.Path("t.exec-review.tsv")
            self.rows = list(enumerate(rows, 1))

    def tokens(value: int) -> dict[str, Any]:
        return {
            "tokens": {
                "input_tokens": value,
                "output_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": value,
            }
        }

    lane = {"rounds": {"実行レビュー": {"1": tokens(5), "2": tokens(30), "3": tokens(40), "4": tokens(7)}}}
    withdrawn = "根拠の所在: 行1のラウンド2の再確認を完了へ記録し直した\n判断主体: レビュー担当"
    table: Any = _Table(
        [
            _row(1, "初回"),
            _row(2, "区分: 前回の見落とし\nA"),
            _row(2, "区分: 前回の見落とし\nB"),
            _row(2, "区分: 修正に起因\nC"),
            _row(2, "区分: 前回から残存\n元の指摘: 行1\n取り下げ", withdrawn),
            _row(5, "表だけにあるround"),
        ]
    )
    result = lane_findings(lane, [table])
    assert result["findings_by_round"] == {
        "1": {"初回の指摘": 1},
        "2": {"前回の見落とし": 2, "修正に起因": 1},
        "5": {"区分なし": 1},
    }
    summary = summarize_findings([{**lane, "exec_review_findings": result}, {"rounds": {"実行レビュー": {"2": tokens(9)}}}])
    categories = summary["categories"]
    assert categories["初回の指摘"]["total_tokens"] == 60
    assert categories["前回の見落とし"]["total_tokens"] == 2 * round(40 * 2 / 3)
    assert categories["修正に起因"]["total_tokens"] == 2 * round(40 / 3)
    assert categories["前回の見落とし"]["findings"] == 2
    assert categories[NO_FINDINGS]["total_tokens"] == 14
    assert categories[NO_FINDINGS]["generated_rounds"] == 1
    assert summary["later_rounds_linked"]["total_tokens"] == 60 + 80 + 14
    assert summary["later_rounds_unlinked"] == {"rounds": 1, "total_tokens": 18, "non_cache_tokens": 9}
    assert summary["table_rounds_without_cost"] == 1
    assert categories["前回の見落とし"]["share_of_later_rounds_non_cache"] == round(round(40 * 2 / 3) / 77, 4)


def test_table_names_scan_long_text_without_spaces_once() -> None:
    """空白の無い長い本文でも、接尾辞から区切りまで戻って名前を取り出す。  pyfltr: allow-comment"""
    text = "あ" * 200_000 + f" plans/2026/12/{PLAN_TABLE}、\\n{OUTSIDE_TABLE}"
    names = table_names(text)
    assert PLAN_TABLE in names
    assert any(name.endswith(OUTSIDE_TABLE) for name in names)
