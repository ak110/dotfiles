from __future__ import annotations

import pytest
import session_evidence_candidates as evidence_candidates
from agent_toolkit._agents_server import tool_descriptions
from agent_toolkit._testing.session_evidence_support import timeline_event


def test_candidate_events_separates_escalations_from_unsuccessful_delegate_returns() -> None:
    """上位判断を求める返却だけをエスカレーションとし、通常の不成功返却から分離する。

    `続行できない理由:`の行を持つ返却に加え、過去の記録に残る旧形式の状態値の返却も読み取り互換としてエスカレーションとする。
    """
    timeline = [
        timeline_event("final-result", 20, "status: needs_escalation\nreason: 認可の不足", record="agent-1"),
        timeline_event("final-result", 30, "status: analysis_failed\nreason: 記録の取得に失敗した", record="agent-2"),
        timeline_event("final-result", 40, "status: failed", record="agent-3"),
        timeline_event("final-result", 50, "状態: needs_escalation\n続行できない理由: 入力の欠落", record="agent-4"),
        timeline_event("final-result", 60, "未解決の指摘数: 0\n続行できない理由: 認可範囲の外にある不良", record="agent-5"),
    ]

    candidates = evidence_candidates._candidate_events(timeline, [], [])  # pylint: disable=protected-access

    assert sorted(candidate["candidate_kind"] for candidate in candidates[:-1]) == ["delegate-return"] * 2 + ["escalation"] * 3
    assert candidates[-1]["included_locators"] == [
        {"record": "agent-1", "line": 20},
        {"record": "agent-2", "line": 30},
        {"record": "agent-3", "line": 40},
        {"record": "agent-4", "line": 50},
        {"record": "agent-5", "line": 60},
    ]


def test_candidate_events_excludes_delegate_returns_that_only_report_success() -> None:
    excluded_texts = [
        "status: completed\noutput_file: /tmp/out.md",
        "受け取り済みの結果を返し直す。\nstatus: completed\nunresolved: 0",
        "Review complete with no unresolved issues found. Final output:\n\nstatus: completed\nunresolved: 0",
        "status: completed\nreviewed_head: abc1234\nunresolved: 0",
        "状態: completed\nレビューしたHEAD: abc1234\n未解決の指摘数: 0",
        "受け取り済みの結果を返し直す。\n状態: completed\n未解決の指摘数: 0",
        "```text\n統合完了\nmerged_head: abc1234\n```",
        "実装完了\n検証結果: 終了コード0、警告なし",
        "```text\n判定: 合格\nround: 1\n```",
        "## 判定結果: 適合\n**判定1（読者適合）: 適合**。根拠は次のとおり。",
    ]
    kept_texts = [
        "統合完了\nmerged_head: abc1234\n想定外事象: 統合後の検査が1件失敗した",
        "status: completed\nreviewed_head: abc1234\nunresolved: 2",
        "状態: completed\nレビューしたHEAD: abc1234\n未解決の指摘数: 2",
        "判定1: 適合\n判定2: 不適合。参照先の見出しが無い",
        "## 判定結果: 一部不適合\n根拠を示す",
        "調査結果を報告する。対象の関数は3件だった。",
        "前置き\nstatus: completed\nunresolved: 1",
    ]
    resumed_preface = (
        "I already retrieved all results. The completion report stands as issued.\n\nstatus: completed\nunresolved: 0"
    )
    timeline = [
        timeline_event("final-result", 10, text, record=f"agent-{index}")
        for index, text in enumerate([*excluded_texts, *kept_texts])
    ]
    timeline.extend(
        [
            timeline_event("user", 1, "レビューを依頼する", record="agent-resumed"),
            timeline_event("user", 8, "再開の指示", record="agent-resumed"),
            timeline_event("final-result", 10, resumed_preface, record="agent-resumed"),
        ]
    )

    candidates = evidence_candidates._candidate_events(timeline, [], [])  # pylint: disable=protected-access

    assert sorted(candidate["text"] for candidate in candidates[:-1]) == sorted([*kept_texts, resumed_preface])
    assert candidates[-1]["excluded"] == {"delegated-record": 2, "normal-delegate-return": len(excluded_texts)}


def test_candidate_events_excludes_successful_shell_delegation_returns() -> None:
    """コマンド実行の委譲で、報告した終了コードが全て0で失敗・警告・診断が無い返却だけを除く。

    シェル実行の委譲は自由記述で結果を返すため、終了コードと件数の記述から成否を判定する。
    非0の終了コード、1件以上の失敗・警告・診断、終了コードの記述が無い返却、およびシェル実行でない委譲の
    同じ本文は、本文の判断を要するため残す。
    """
    delivery = (
        "<agent-toolkit-auto-inserted> 次のコマンドを実行し、結果を報告せよ。"
        " 実行するコマンド: make test </agent-toolkit-auto-inserted>"
    )
    returns = {
        "shell-ok-1": '- 終了コード: `0`（正常終了）\n- 警告行・失敗行: なし（`failed":0`, `warning":0`, `diagnostics":0`）',
        "shell-ok-2": "- 終了コード: `exit=0`\n- pyfltrサマリー: 失敗0件・警告0件、`diagnostics` = 0件",
        "shell-nonzero": "- 終了コード: 1\n- 失敗行: test_x",
        "shell-warning": "- 終了コード: 0\n- 警告: 2件",
        "shell-diagnostics": '- exit=0\n- summary: {"diagnostics":3}',
        "shell-no-code": "実行しました。問題はありませんでした。",
        "shell-unexpected": "- 終了コード: 0\n想定外事象: 初回は権限不足で失敗し、再実行した",
    }
    timeline: list[dict[str, object]] = []
    for record, text in returns.items():
        timeline.append(timeline_event("user", 1, delivery, record=record))
        timeline.append(timeline_event("final-result", 5, text, record=record))
    timeline.append(timeline_event("user", 1, "調査を依頼する", record="not-shell"))
    timeline.append(timeline_event("final-result", 5, returns["shell-ok-1"], record="not-shell"))

    candidates = evidence_candidates._candidate_events(timeline, [], [])  # pylint: disable=protected-access

    kept = sorted(locator["record"] for candidate in candidates[:-1] for locator in candidate["locators"])
    assert kept == ["not-shell", "shell-diagnostics", "shell-no-code", "shell-nonzero", "shell-unexpected", "shell-warning"]
    assert candidates[-1]["excluded"]["normal-delegate-return"] == 2


@pytest.mark.parametrize(
    "inserted",
    [
        "# AGENTS.md instructions for /repo\n\n<INSTRUCTIONS>",
        "<environment_context>設定</environment_context>",
        "<atk-auto source='rules_context'>規範</atk-auto>",
    ],
)
def test_codex_project_instructions_do_not_change_delegation_kind_or_resume(inserted: str) -> None:
    """Codexの先頭注入を除いた配送本文からshell委譲と再開を判定する。"""
    record = "codex-shell"
    timeline = [
        timeline_event("user", 1, inserted, record=record, runtime_inserted=True),
        timeline_event(
            "user", 2, "<atk-auto>次のコマンドを実行し、結果を報告せよ。 実行するコマンド: true</atk-auto>", record=record
        ),
        timeline_event("final-result", 3, "- 終了コード: `0`\n- 警告: 0件", record=record),
    ]

    shell_records, resumed_records = evidence_candidates._delegation_record_kinds(timeline)  # pylint: disable=protected-access
    candidates = evidence_candidates._candidate_events(timeline, [], [])  # pylint: disable=protected-access

    assert shell_records == {record}
    assert not resumed_records
    assert candidates[-1]["excluded"]["normal-delegate-return"] == 1
    assert all(candidate["candidate_kind"] != "delegate-return" for candidate in candidates[:-1])
    timeline.append(timeline_event("user", 4, "再開して確認する", record=record))
    assert evidence_candidates._delegation_record_kinds(timeline) == ({record}, {record})  # pylint: disable=protected-access


def test_shell_delegation_marker_matches_agents_server_prompt() -> None:

    prompt = tool_descriptions.shell_prompt("true", "終了コードを返す")
    assert prompt.startswith(evidence_candidates._SHELL_DELEGATION_MARKER)  # pylint: disable=protected-access


def test_candidate_events_includes_delegate_returns_without_status_line() -> None:
    timeline = [
        timeline_event("final-result", 30, "調査結果を報告する。\n対象の関数は3件だった。", record="agent-1"),
        timeline_event("final-result", 40, "対応を完了した。"),
    ]

    candidates = evidence_candidates._candidate_events(timeline, [], [])  # pylint: disable=protected-access

    assert [candidate["candidate_kind"] for candidate in candidates[:-1]] == ["delegate-return"]
    assert candidates[-1]["included_locators"] == [{"record": "agent-1", "line": 30}]


def test_candidate_events_aggregates_delegate_returns_sharing_a_reason() -> None:
    shared_prefix = "確認に必要な条件 " * 15
    timeline = [
        timeline_event("final-result", 20, f"続行できない理由: {shared_prefix}認可の不足", record="agent-1"),
        timeline_event("final-result", 30, f"続行できない理由: {shared_prefix}認可の不足", record="agent-2"),
        timeline_event("final-result", 40, f"続行できない理由: {shared_prefix}入力の欠落", record="agent-3"),
    ]

    candidates = evidence_candidates._candidate_events(timeline, [], [])  # pylint: disable=protected-access

    assert sorted(candidate["count"] for candidate in candidates[:-1]) == [1, 2]
    assert candidates[-1]["count"] == 2
    assert candidates[-1]["included_locator_count"] == 3


@pytest.mark.parametrize(
    ("body", "shell"),
    [
        ("状態: completed\n未解決の指摘数: 0", False),
        ("status: completed\nunresolved: 0", False),
        ("統合完了", False),
        ("実装完了\n検証結果: 成功", False),
        ("判定: 合格", False),
        ("判定1: 適合\n判定2: 適合", False),
        ("終了コード: 0\n警告なし", True),
    ],
)
def test_candidate_keeps_improvement_in_every_normal_return(body: str, shell: bool) -> None:
    note = "  気付いた改善点: CLIの回避操作を繰り返した。"
    text = body + "\n" + note
    timeline = [timeline_event("final-result", 2, text, record="agent-case")]
    if shell:
        timeline.insert(
            0,
            timeline_event(
                "user",
                1,
                "<agent-toolkit-auto-inserted> 次のコマンドを実行し、結果を報告せよ。"
                " 実行するコマンド: make test </agent-toolkit-auto-inserted>",
                record="agent-case",
            ),
        )
    candidates = evidence_candidates._candidate_events(timeline, [], [])  # pylint: disable=protected-access
    assert len(candidates[:-1]) == 1
    assert candidates[0]["candidate_kind"] == "delegate-return"
    assert candidates[0]["text"] == text
    assert candidates[-1]["excluded"].get("normal-delegate-return", 0) == 0
