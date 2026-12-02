from __future__ import annotations

import argparse
import datetime
import json
import os
import weakref
from pathlib import Path
from typing import Any

import cost_metrics
import pytest
import session_ci_failure_evidence
import session_review_evidence
from agent_toolkit._atk import run_script
from agent_toolkit._common import session_family
from agent_toolkit._common.session_family import _load_records_checked, _RecordLoad
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.session_evidence_support import agy_step, write_agy_log, write_jsonl
from cost_metrics import _add_ci_failure_evidence, _new_week, _queue_metrics, _scan_sessions, _week, first_pass_metrics

_CHILD = "11111111-1111-4111-8111-111111111111"


def _claude(time: str, *, child: str | None = None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = [
        {"timestamp": time, "type": "user", "message": {"role": "user", "content": "/process-wi"}},
        {
            "timestamp": time,
            "type": "assistant",
            "message": {
                "id": "message",
                "role": "assistant",
                "content": [],
                "usage": {
                    "input_tokens": 10,
                    "cache_creation_input_tokens": 20,
                    "cache_read_input_tokens": 30,
                    "output_tokens": 40,
                },
            },
        },
    ]
    entries.append(entries[-1])
    if child:
        entries.extend(
            [
                {
                    "timestamp": time,
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "id": "start", "name": "mcp__agents_server__start", "input": {}}],
                    },
                },
                {
                    "timestamp": time,
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "start", "content": "完了"}],
                    },
                    "toolUseResult": {"session_id": child},
                },
            ]
        )
    return entries


def _codex(time: str, identity: str) -> list[dict[str, Any]]:
    usage = {
        "input_tokens": 100,
        "cached_input_tokens": 25,
        "output_tokens": 50,
        "reasoning_output_tokens": 30,
        "total_tokens": 150,
    }
    return [
        {"timestamp": time, "type": "session_meta", "payload": {"id": identity}},
        {
            "timestamp": time,
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {"last_token_usage": usage, "total_token_usage": usage}},
        },
    ]


def _commit(repo: Path, time: str) -> None:
    git_repository.commit_all(repo, "試験データ", env={**os.environ, "GIT_AUTHOR_DATE": time, "GIT_COMMITTER_DATE": time})


@pytest.fixture(name="dataset")
def _dataset(tmp_path: Path) -> tuple[Path, Path, Path]:
    claude, codex = tmp_path / "任意のClaude記録", tmp_path / "任意のCodex記録"
    time = "2026-10-06T12:00:00+00:00"
    write_jsonl(claude / "project-a" / "parent.jsonl", _claude(time, child=_CHILD))
    write_jsonl(claude / "project-a" / "parent" / "subagents" / "agent-sub.jsonl", _claude(time))
    write_jsonl(codex / f"2026/10/06/rollout-child-{_CHILD}.jsonl", _codex(time, _CHILD))
    write_jsonl(codex / "2026/10/06/rollout-other.jsonl", _codex(time, "other"))
    repo = git_repository.init_repository(tmp_path / "notes")
    for target, kind in (
        ("adopted/same.md", "awi"),
        ("two/adopted/same.md", "awi"),
        ("adopted/question.md", "uwi"),
        ("rejected/no.md", "awi"),
    ):
        path = repo / target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntype: '{kind}'\n---\n# 試験\n", encoding="utf-8")
    table = repo / "plans/ci/check.exec-review.tsv"
    table.parent.mkdir(parents=True)
    rows = [
        ["1", "exec-review", "場所", "指摘1", "要件", "修正", ""],
        ["5", "implementation-review", "場所", "指摘2", "詳細", "", "根拠あり"],
        ["9", "plan-conformance", "場所", "除外", "実装", "", "根拠あり"],
        ["8", "plan-review", "場所", "除外", "仕様", "", "根拠あり"],
        ["7", "independent", "場所", "除外", "実装", "", "根拠あり"],
    ]
    table.write_text(
        "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n" for row in rows), encoding="utf-8"
    )
    (repo / "plans/empty.exec-review.tsv").write_text("", encoding="utf-8")
    _commit(repo, time)
    return claude, codex, repo


def _run(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], *period: str) -> list[dict[str, Any]]:
    claude, codex, repo = dataset
    arguments = [
        "--",
        "--claude-projects-dir",
        str(claude),
        "--codex-sessions-dir",
        str(codex),
        "--private-notes",
        str(repo),
        *period,
    ]
    assert run_script.dispatch(argparse.Namespace(script_name="cost-metrics", script_args=arguments)) == 0
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_weekly_metrics(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-13")
    first, second = [event for event in events if event["kind"] == "cost-metrics-week"]
    coverage = events[-1]
    assert [first["week"], second["week"]] == ["2026-10-05", "2026-10-12"]
    assert first["adopted_awi_count"] == 1
    assert first["root_session_count"] == {"all": 2, "process-wi": 1}
    assert first["tokens"]["all"]["total"] == {
        "input_tokens": 170,
        "cache_creation_input_tokens": 40,
        "cache_read_input_tokens": 110,
        "output_tokens": 180,
    }
    assert first["tokens_per_awi"]["process-wi"]["output_tokens"] == 130
    assert second["adopted_awi_count"] == 0
    assert second["tokens_per_awi"] == {"all": None, "process-wi": None}
    assert coverage["unresolved_delegate_count"] == 0
    assert "codex_archive" not in coverage["scan_roots"]
    automatic = _run(dataset, capsys, "--since", "2026-10-05")[0]
    fixed_until = first["first_pass"][0]["until"]
    for row in automatic["first_pass"]:
        assert datetime.datetime.fromisoformat(row["until"]) >= datetime.datetime.fromisoformat(fixed_until)
        row["until"] = fixed_until
    assert automatic == first


def test_tokens_match_stats_total(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, codex, _ = dataset
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    # 既存CLIは標準のsessions配置を使うため、同じrolloutをその配置へ移す。
    codex_home = codex.parent / "codex-home"
    codex.rename(codex_home)
    sessions = codex_home / "sessions"
    sessions.mkdir()
    (codex_home / "2026").rename(sessions / "2026")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    assert session_review_evidence.main([str(claude / "project-a/parent.jsonl"), "--stats"]) == 0
    total = next(
        json.loads(line)["tokens"] for line in capsys.readouterr().out.splitlines() if json.loads(line)["kind"] == "stats-total"
    )
    assert events[0]["tokens"]["process-wi"]["total"] == total


def test_session_usd_rows_use_reported_parent_and_priced_delegate(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    claude, codex, _ = dataset
    parent = _claude("2026-10-06T12:00:00Z", child=_CHILD)
    parent[0]["cwd"] = "/work"
    parent.append({"type": "cost-state", "timestamp": "2026-10-06T12:01:00Z", "totalCostUSD": 14.5})
    parent.extend(
        [
            {
                "type": "api-request-blob",
                "timestamp": "2026-10-06T12:02:00Z",
                "message": {
                    "id": "request-copy",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1000, "output_tokens": 100},
                },
            },
            {
                "type": "api-request-blob",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "start", "content": "写し"}]},
                "toolUseResult": {"session_id": "not-a-launched-session"},
            },
        ]
    )
    write_jsonl(claude / "project-a/parent.jsonl", parent)
    child_path = codex / f"2026/10/06/rollout-child-{_CHILD}.jsonl"
    child = _codex("2026-10-06T12:00:01Z", _CHILD)
    child.insert(1, {"type": "turn_context", "timestamp": "2026-10-06T12:00:01Z", "payload": {"model": "gpt-6-sol"}})
    write_jsonl(child_path, child)
    os.utime(child_path, (0, 0))
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    sessions = {event["session_id"]: event for event in events if event["kind"] == "cost-metrics-session"}
    assert set(sessions) == {"parent", "other"}
    assert sessions["parent"]["estimated_usd"] == pytest.approx(14.500655)
    assert sessions["parent"]["breakdown"]["claude_subagents"]["known_usd"] == 0
    assert sessions["parent"]["breakdown"]["delegates"]["known_usd"] == pytest.approx(0.000655)
    assert sessions["parent"]["cwd"] == "/work"
    assert not sessions["parent"]["incomplete"]
    assert sessions["other"]["estimated_usd"] is None
    assert sessions["other"]["unknown_responses"] == 1
    assert events[-1]["pricing"]["as_of"]
    assert events[-1]["pricing"]["sources"]
    assert events[-1]["pricing"]["formula"]


def test_review_metrics_exec_review_only(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    """読み取り互換trackを含め、実行レビューの行だけで件数と率を計算する。"""
    first = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")[0]
    assert first["review"] == {
        "table_count": 2,
        "rounds": {"0": 1, "1": 0, "2": 0, "3": 0, "4": 0, "5": 1, "6+": 0},
        "levels": {"要件": 1, "仕様": 0, "詳細": 1, "実装": 0, "未記録": 0},
        "finding_count": 2,
        "without_modification_count": 1,
        "excluded_judgment_count": 0,
        "excluded_judgments": [],
        "five_or_more_ratio": 0.5,
        "without_modification_ratio": 0.5,
    }


def test_review_metrics_distinguish_storage_roots(
    dataset: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, repo = dataset
    old = repo / "plans/ci/check.exec-review.tsv"
    new = repo / "wi-processing-lists/ci/check.exec-review.tsv"
    new.parent.mkdir(parents=True)
    row = ["3", "exec-review", "場所", "新根の指摘", "仕様", "修正", ""]
    new.write_text("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n", encoding="utf-8")
    _commit(repo, "2026-10-06T13:00:00Z")
    config = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    for directory, name in (
        ("plans", old.name),
        ("wi-processing-lists", new.name),
        ("wi-processing-lists", "empty.exec-review.tsv"),
    ):
        working = config / directory / name
        working.parent.mkdir(parents=True, exist_ok=True)
        working.write_text("", encoding="utf-8")

    since = datetime.datetime.fromisoformat("2026-10-06T10:00:00Z")
    until = datetime.datetime.fromisoformat("2026-10-06T14:00:00Z")
    week = _new_week(_week(since))
    ambiguous = {"review_tables": [old.name]}
    unique = {"review_tables": ["empty.exec-review.tsv"]}
    week["first_pass"] = [{"stage": "review", "units": [ambiguous, unique]}]
    coverage = _queue_metrics(repo, {week["week"]: week}, since, until)

    assert week["review"]["table_count"] == 3
    assert week["review"]["rounds"] == {"0": 1, "1": 0, "2": 0, "3": 1, "4": 0, "5": 1, "6+": 0}
    assert ambiguous == {"review_tables": [old.name]}
    assert unique == {"review_tables": ["empty.exec-review.tsv"], "finding_count": 0, "accepted_finding_count": 0}
    assert coverage["unsaved_table_count"] == 1


def _current_adoption(dataset, capsys) -> dict[str, Any]:
    claude, codex, repo = dataset
    arguments = [
        "--",
        "--since",
        "2026-10-05",
        "--until",
        "2026-10-12",
        "--private-notes",
        str(repo),
        "--claude-projects-dir",
        str(claude),
        "--codex-sessions-dir",
        str(codex),
    ]
    assert run_script.dispatch(argparse.Namespace(script_name="review-adoption", script_args=arguments)) == 0
    periods = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return next(event for event in periods if event["kind"] == "review-adoption-period" and event["period"] == "current")


def test_review_metrics_exclude_judgments_from_both_public_metrics(dataset, capsys) -> None:
    _claude, _codex, repo = dataset
    table = repo / "plans/ci/check.exec-review.tsv"
    rows = [["9", "exec-review", "場所", f"実装時の判断: 記録{number}", "要件", "", "判断の引き継ぎ"] for number in range(8)]
    rows.insert(3, ["9", "plan-review", "場所", "別track", "要件", "", ""])
    rows.extend(
        [
            ["1", "exec-review", "場所", "採用", "仕様", "修正", ""],
            ["1", "exec-review", "場所", "見送り", "仕様", "", "根拠の所在: メインの技術判断"],
            ["2", "exec-review", "場所", "撤回", "詳細", "", "根拠の所在: レビュー担当が撤回"],
            ["2", "exec-review", "場所", "未応答", "実装", "", ""],
        ]
    )
    table.write_text(
        "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n" for row in rows), encoding="utf-8"
    )
    _commit(repo, "2026-10-07T12:00:00Z")
    review = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")[0]["review"]
    assert review["finding_count"] == 4
    assert review["levels"] == {"要件": 0, "仕様": 2, "詳細": 1, "実装": 1, "未記録": 0}
    assert review["without_modification_count"] == 2
    assert review["without_modification_ratio"] == 0.5
    assert review["rounds"] == {"0": 1, "1": 0, "2": 1, "3": 0, "4": 0, "5": 0, "6+": 0}
    assert review["five_or_more_ratio"] == 0
    assert review["excluded_judgment_count"] == 8
    assert review["excluded_judgments"] == [{"table": str(table), "row": number} for number in (1, 2, 3, 5, 6, 7, 8, 9)]
    current = _current_adoption(dataset, capsys)
    assert (current["adopted"], current["rejected"], current["unanswered"]) == (1, 2, 1)
    assert current["by_reason"] == {"判断主体不明": 2}
    assert current["excluded_judgments"] == review["excluded_judgments"]
    assert current["excluded_judgment_count"] == review["excluded_judgment_count"]


def test_review_metrics_exclude_rows_written_with_the_documented_self_record_label(dataset, capsys) -> None:
    """規範が定める書き出しで担当が足した3種類の行を、両CLIが指摘の件数から外す。

    書き出しと規範の現物の一致は`agent-toolkit/review_table_label_invariant_test.py`が確かめる。
    """
    label = "担当の記録:"
    _claude, _codex, repo = dataset
    table = repo / "plans/ci/check.exec-review.tsv"
    rows = [
        # 実装中の判断、完成条件の除外の判断、統合時の競合解消（対応内容が埋まる）の順。
        ["9", "exec-review", f"{label} 実装中の判断（入力境界）", "解釈を記録する", "要件", "", "判断の引き継ぎ"],
        ["9", "exec-review", f"{label} 完成条件3の除外", "条件を外す", "仕様", "", "根拠の所在: メインの技術判断"],
        ["9", "exec-review", f"{label} 統合rebaseの競合解消", "両方の変更を保つ", "実装", "解消した", ""],
        ["1", "exec-review", "file.py", "担当の記録: を引用しただけの通常の指摘", "仕様", "修正", ""],
        ["1", "exec-review", "file.py", "見送り", "詳細", "", "根拠の所在: レビュー担当が撤回"],
    ]
    table.write_text(
        "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n" for row in rows), encoding="utf-8"
    )
    _commit(repo, "2026-10-07T12:00:00Z")
    review = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")[0]["review"]
    assert review["finding_count"] == 2
    assert review["levels"] == {"要件": 0, "仕様": 1, "詳細": 1, "実装": 0, "未記録": 0}
    assert review["excluded_judgments"] == [{"table": str(table), "row": number} for number in (1, 2, 3)]
    current = _current_adoption(dataset, capsys)
    assert (current["adopted"], current["rejected"], current["unanswered"]) == (1, 1, 0)
    assert current["by_reason"] == {"判断主体不明": 1}
    assert current["by_level"] == {
        "仕様": {"adopted": 1, "rejected": 0, "transferred": 0, "unanswered": 0},
        "詳細": {"adopted": 0, "rejected": 1, "transferred": 0, "unanswered": 0},
    }
    assert current["excluded_judgment_count"] == 3


def test_review_metrics_share_transfer_and_legacy_interpretation(dataset, capsys) -> None:
    _claude, _codex, repo = dataset
    table = repo / "plans/ci/check.exec-review.tsv"
    rows = [
        ["1", "exec-review", "file.py", "採用", "仕様", "修正", ""],
        [
            "1",
            "exec-review",
            "file.py",
            "移管",
            "詳細",
            "",
            "根拠の所在: 次回へ登録\n判断主体: 統括\n移管先: 20261104-183257-001.md",
        ],
        ["1", "exec-review", "file.py", "見送り", "仕様", "", "根拠の所在: 指摘をメインが見送った\n判断主体: メイン"],
        ["1", "exec-review", "file.py", "撤回", "詳細", "", "根拠の所在: 前提を再確認\n判断主体: レビュー担当"],
        [
            "1",
            "exec-review",
            "file.py",
            "旧移管",
            "詳細",
            "",
            "根拠の所在: レビュー担当が後続AWIへ移せると区分し、ユーザーの発話に基づきメインが次回へ回すと判断。"
            "AWI 20261104-183257-001.mdへ登録した",
        ],
        ["1", "exec-review", "file.py", "旧見送り", "仕様", "", "根拠の所在: メインの技術判断"],
        ["1", "exec-review", "file.py", "未応答", "実装", "", ""],
    ]
    table.write_text(
        "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n" for row in rows), encoding="utf-8"
    )
    before = table.read_bytes()
    review = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")[0]["review"]
    current = _current_adoption(dataset, capsys)
    assert review["finding_count"] == 7
    assert review["without_modification_count"] == current["rejected"] == 4
    assert review["without_modification_ratio"] == pytest.approx(4 / 7)
    assert (current["adopted"], current["transferred"], current["unanswered"]) == (1, 1, 1)
    assert current["by_level"]["詳細"] == {"adopted": 0, "rejected": 2, "transferred": 1, "unanswered": 0}
    assert current["by_model"]["モデル不明"]["transferred"] == 1
    assert current["by_reason"] == {"判断による見送り": 1, "レビュー担当の前提の誤り・撤回": 1, "判断主体不明": 2}
    assert table.read_bytes() == before


def test_coverage_reports_missing_weeks(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    claude, _, repo = dataset
    write_jsonl(claude / "project-b/missing.jsonl", _claude("2026-10-06T13:00:00Z", child="missing-child"))
    (claude / "project-b/broken.jsonl").write_bytes(b"\xff")
    (repo / "plans/broken.exec-review.tsv").write_text("不正な表", encoding="utf-8")
    _commit(repo, "2026-10-06T13:00:00Z")
    unsaved = Path.home() / ".claude/plans/current.exec-review.tsv"
    unsaved.parent.mkdir(parents=True, exist_ok=True)
    unsaved.write_text("", encoding="utf-8")
    old = claude / "project-b/old.jsonl"
    old.write_text("不正な旧記録", encoding="utf-8")
    os.utime(old, (0, 0))
    events = _run(dataset, capsys, "--since", "2026-09-28", "--until", "2026-10-12")
    assert events[0]["missing_token_records"] == {"claude": True, "codex": True}
    coverage = events[-1]
    assert coverage["by_runtime"]["claude"]["unreadable_record_count"] == 1
    assert coverage["unreadable_table_count"] == 1
    assert coverage["unsaved_table_count"] == 1
    assert coverage["unresolved_delegate_count"] == 1


def test_agy_delegate_keeps_runtime_coverage(
    dataset: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """探索rootの外にあるAntigravityの委譲先も、トークンと被覆範囲へ加える。"""
    claude, _, _ = dataset
    identity = "22222222-2222-4222-8222-222222222222"
    time = "2026-10-06T13:00:00Z"
    write_jsonl(claude / "project-b/agy-parent.jsonl", _claude(time, child=identity))
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    write_agy_log(
        state,
        identity,
        [
            {
                "timestamp": time,
                **agy_step(1, "agent_response", "DONE", usage={"input_tokens": 3, "output_tokens": 4, "cache_read_tokens": 5}),
            }
        ],
    )
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    assert events[0]["tokens"]["all"]["by_runtime"]["agy"] == {
        "input_tokens": 3,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 5,
        "output_tokens": 4,
    }
    assert events[-1]["by_runtime"]["agy"]["oldest_record_at"] == "2026-10-06T13:00:00+00:00"
    log = next(state.rglob(f"{identity}.jsonl"))
    log.write_bytes(b"\xff")
    failed = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")[-1]
    assert failed["by_runtime"]["agy"]["unreadable_record_count"] == 1
    assert failed["unresolved_delegate_count"] == 1


def test_adoption_counts_rename_into_adopted(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    _, _, repo = dataset
    source = repo / "pending/moved.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\ntype: awi\n---\n# 採用の移動\n", encoding="utf-8")
    _commit(repo, "2026-10-06T13:00:00Z")
    source.rename(repo / "adopted/moved.md")
    _commit(repo, "2026-10-07T13:00:00Z")
    week = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")[0]
    assert week["adopted_awi_count"] == 2


def test_current_adoption_ignores_migration_and_body_edits(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, repo = dataset
    path = repo / "2026/10/20261007-120000-001.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\ntype: awi\nstate: inbox\n---\n# 変更\n", encoding="utf-8")
    question = path.with_name("20261007-120000-002.md")
    question.write_text("---\ntype: uwi\nstate: inbox\n---\n質問\n", encoding="utf-8")
    _commit(repo, "2026-10-07T12:00:00Z")
    for item in (path, question):
        item.write_text(item.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
    _commit(repo, "2026-10-08T12:00:00Z")
    legacy = repo / "adopted/same.md"
    moved = path.with_name("same.md")
    legacy.rename(moved)
    moved.write_text("---\ntype: awi\nstate: adopted\n---\n# 移設\n", encoding="utf-8")
    _commit(repo, "2026-10-13T12:00:00Z")
    path.write_text(path.read_text(encoding="utf-8") + "本文の変更\n", encoding="utf-8")
    _commit(repo, "2026-10-14T12:00:00Z")
    first, second = [
        event
        for event in _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-19")
        if event["kind"] == "cost-metrics-week"
    ][:2]
    assert first["adopted_awi_count"] == 2
    assert second["adopted_awi_count"] == 0
    assert second["tokens_per_awi"] == {"all": None, "process-wi": None}


@pytest.mark.parametrize("period", [("--since", "不正"), ("--since", "2026-10-13", "--until", "2026-10-05")])
def test_invalid_period_has_next_action(period: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    assert run_script.dispatch(argparse.Namespace(script_name="cost-metrics", script_args=["--", *period])) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["kind"] == "error"
    assert "次の操作" in error["next_action"]


def test_weekly_hook_notices_follow_root_week(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    claude, codex, _ = dataset
    body = '<atk-auto source="response-language" kind="block">英語主体と判定</atk-auto>'
    child = codex / f"2026/10/06/rollout-child-{_CHILD}.jsonl"
    entries = _codex("2026-10-14T12:00:00+00:00", _CHILD)
    entries.append(
        {
            "timestamp": "2026-10-14T12:00:00+00:00",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "blocked",
                "output": [
                    {"type": "input_text", "text": f"Script error:\nCommand blocked by PreToolUse hook: {body}"},
                ],
            },
        }
    )
    write_jsonl(child, entries)
    parent = claude / "project-a" / "parent.jsonl"
    entries = _claude("2026-10-06T12:00:00+00:00", child=_CHILD)
    entries.append(
        {
            "timestamp": "2026-10-06T12:00:00+00:00",
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "blocked",
                        "is_error": True,
                        "content": f"<tool_use_error>{body}</tool_use_error>",
                    },
                ],
            },
        }
    )
    write_jsonl(parent, entries)
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-13")
    notices = [event for event in events if event["kind"] == "cost-metrics-hook-notice"]
    assert [(event["week"], event["runtime"], event["hook"], event["tag"], event["count"]) for event in notices] == [
        ("2026-10-05", "claude", "response-language", "block", 1),
        ("2026-10-05", "codex", "response-language", "block", 1),
    ]


def test_history_ignores_non_wi_yaml_and_keeps_prior_adoption(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, repo = dataset
    legacy = repo / "feedback/inbox/20260616-212930-001.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("---\ncreated: 2026-06-16\ntarget: `write-plan`\n---\n旧feedback\n", encoding="utf-8")
    adopted = repo / "adopted/same.md"
    adopted.write_text(adopted.read_text(encoding="utf-8") + "本文更新\n", encoding="utf-8")
    _commit(repo, "2026-10-13T12:00:00Z")
    events = _run(dataset, capsys, "--since", "2026-10-12", "--until", "2026-10-19")
    assert events[0]["adopted_awi_count"] == 0
    assert events[-1]["kind"] == "cost-metrics-coverage"


@pytest.mark.parametrize("invalid", ["type: awi\nstate: `adopted`", "type: awi\nstate: broken"])
def test_history_invalid_wi_identifies_path_and_commit(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], invalid: str
) -> None:
    """WI配置のYAML・状態の不正は所在付きで失敗し、正常な集計と誤認させない。"""
    claude, codex, repo = dataset
    relative = "2026/10/20261013-120000-001.md"
    path = repo / relative
    path.parent.mkdir(parents=True)
    path.write_text(f"---\n{invalid}\n---\nAWI\n", encoding="utf-8")
    _commit(repo, "2026-10-13T12:00:00Z")
    arguments = [
        "--",
        "--since",
        "2026-10-12",
        "--until",
        "2026-10-19",
        "--claude-projects-dir",
        str(claude),
        "--codex-sessions-dir",
        str(codex),
        "--private-notes",
        str(repo),
    ]
    assert run_script.dispatch(argparse.Namespace(script_name="cost-metrics", script_args=arguments)) == 2
    event = json.loads(capsys.readouterr().out)
    assert event["kind"] == "error"
    assert relative in event["text"]
    commit = git_repository.run_git(repo, "rev-parse", "HEAD").stdout.strip()
    assert f"commit={commit}" in event["text"]


@pytest.mark.parametrize("child_time", ["2026-10-06T12:00:00Z", "2026-09-01T12:00:00Z"])
def test_old_mtime_parent_reference_excludes_independent_child(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], child_time: str
) -> None:
    claude, codex, _ = dataset
    parent = claude / "project-a/parent.jsonl"
    write_jsonl(parent, _claude("2026-09-01T12:00:00Z", child=_CHILD))
    os.utime(parent, (0, 0))
    write_jsonl(codex / f"2026/10/06/rollout-child-{_CHILD}.jsonl", _codex(child_time, _CHILD))
    since = datetime.datetime(2026, 10, 5, tzinfo=datetime.UTC)

    sessions, candidates, coverage = _scan_sessions({"claude": claude, "codex": codex}, since)
    assert {session.item.record_id for session in sessions} == {"codex:other"}
    assert "parent" in candidates and _CHILD in candidates
    assert all(not session.item.records for session in sessions)
    assert coverage["by_runtime"]["claude"]["oldest_record_at"] == "2026-10-06T12:00:00+00:00"
    assert coverage["by_runtime"]["claude"]["unreadable_record_count"] == 0
    events = _run(dataset, capsys, "--since", since.isoformat(), "--until", "2026-10-12T00:00:00Z")
    week = next(event for event in events if event["kind"] == "cost-metrics-week")
    assert week["root_session_count"] == {"all": 1, "process-wi": 0}
    assert week["tokens"]["all"]["total"] == {
        "input_tokens": 75,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 25,
        "output_tokens": 50,
    }
    assert [event["session_id"] for event in events if event["kind"] == "cost-metrics-session"] == ["other"]
    assert events[-1]["unresolved_delegate_count"] == 0


class _TrackedEntry(dict[str, Any]):
    pass


def test_cost_metrics_releases_family_before_next_root(
    dataset: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original = _load_records_checked
    references: dict[str, list[weakref.ReferenceType[_TrackedEntry]]] = {}

    def tracked(path: str | None, **_kwargs: Any) -> _RecordLoad:
        assert path is not None
        group = "other" if Path(path).name == "rollout-other.jsonl" else "parent"
        assert all(reference() is None for key, refs in references.items() if key != group for reference in refs)
        loaded = original(path)
        assert loaded.records is not None
        records = []
        for record in loaded.records:
            entry = _TrackedEntry(record.entry)
            references.setdefault(group, []).append(weakref.ref(entry))
            records.append(record._replace(entry=entry))
        return loaded._replace(records=records)

    monkeypatch.setattr(session_family, "_load_records_checked", tracked)
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    assert events[0]["root_session_count"]["all"] == 2
    assert set(references) == {"parent", "other"}
    assert all(reference() is None for refs in references.values() for reference in refs)


def test_first_pass_preserves_failure_and_period() -> None:
    """再送・修正版で最初の失敗を消さず、初回の期間へ割り当てる。"""
    start = datetime.datetime.fromisoformat("2026-10-01T00:00:00+00:00")
    end = datetime.datetime.fromisoformat("2026-11-01T00:00:00+00:00")
    first = {
        "work": "plans/a.md",
        "stage": "ci",
        "timestamp": start,
        "source": "run:1",
        "workflow": "process-wi",
        "outcome": "failure",
        "version": "a",
        "environment": "linux",
    }
    fixed = dict(first, timestamp=end, source="run:2", outcome="success", version="b")
    rows = first_pass_metrics([first, first, fixed], start, end)
    assert len(rows) == 1
    assert rows[0]["observed_count"] == 1
    assert rows[0]["first_success_count"] == 0
    assert rows[0]["unresolved_count"] == 0
    assert rows[0]["units"][0]["version"] == "a"
    assert not first_pass_metrics([first, fixed], start + datetime.timedelta(days=1), end)


def test_first_pass_missing_is_not_success() -> None:
    now = datetime.datetime.fromisoformat("2026-10-01T00:00:00+00:00")
    events = [
        {"work": str(i), "stage": "review", "timestamp": now, "source": str(i), "workflow": "unknown", "outcome": outcome}
        for i, outcome in enumerate(("unknown", "not-performed"))
    ]
    row = first_pass_metrics(events, now, now)[0]
    assert row["observed_count"] == 0
    assert row["first_success_ratio"] is None
    assert row["unknown_count"] == row["not_performed_count"] == 1


def test_first_ci_failure_evidence_is_opt_in_and_uses_the_recorded_run(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, _, _ = dataset
    time = "2026-10-06T12:00:00+00:00"
    url = "https://github.com/example/project/actions/runs/21"
    entries = _claude(time)
    calls_and_results = (
        ("table", "atk review-table show /plans/one.exec-review.tsv", ""),
        ("first", "atk wait-ci", f"CI: completed/failure {url}"),
        ("retry", "atk wait-ci", f"CI: completed/success {url}"),
    )
    for second, (call_id, command, result) in enumerate(calls_and_results, 1):
        for role, item in (
            ("assistant", {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}),
            ("user", {"type": "tool_result", "tool_use_id": call_id, "content": result}),
        ):
            entries.append(
                {"timestamp": f"2026-10-06T12:00:0{second}+00:00", "type": role, "message": {"role": role, "content": [item]}}
            )
    write_jsonl(claude / "project-a" / "parent.jsonl", entries)
    calls = []

    def collect(run_url: str) -> dict[str, Any]:
        calls.append(run_url)
        return {"commit": "b" * 40, "jobs": [{"job": "unit-tests", "steps": ["pytest"]}]}

    monkeypatch.setattr(session_ci_failure_evidence, "collect", collect)
    period = ("--since", "2026-10-05", "--until", "2026-10-12")
    ordinary = _run(dataset, capsys, *period)[0]
    assert not calls
    assert all("ci_failure_evidence" not in unit for item in ordinary["first_pass"] for unit in item["units"])
    with_evidence = _run(dataset, capsys, *period, "--ci-failure-evidence")[0]
    failed = [unit for item in with_evidence["first_pass"] for unit in item["units"] if unit["first_outcome"] == "failure"]
    assert calls == [url]
    assert len(failed) == 1
    assert failed[0]["attempts"] == 1
    assert failed[0]["ci_failure_evidence"]["jobs"] == [{"job": "unit-tests", "steps": ["pytest"]}]


def test_ci_failure_evidence_excludes_duplicates_without_dropping_distinct_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    base = {
        "repository": "example/project",
        "commit": "a" * 40,
        "workflow_id": 6,
        "head_branch": "develop",
        "head_repository_id": 31,
        "event": "push",
    }
    observations = {
        "rerun": {**base, "run_number": 5},
        "first": {**base, "run_number": 4},
        "other-commit": {**base, "commit": "b" * 40, "run_number": 6},
        "other-workflow": {**base, "workflow_id": 7, "run_number": 2},
        "other-trigger": {**base, "event": "pull_request", "pull_request": 18, "run_number": 7},
        "other-pull": {**base, "event": "pull_request", "pull_request": 19, "run_number": 8},
        "input-unknown": {**base, "event": "workflow_dispatch", "run_number": 9},
    }
    requests = []

    def collect(url: str) -> dict[str, Any]:
        requests.append(url)
        return {**observations[url], "jobs": [{"job": "tests"}]}

    monkeypatch.setattr(cost_metrics, "collect_ci_failure", collect)
    units: list[dict[str, Any]] = [{"run_url": url} for url in (*observations, "first")]
    weeks = {
        "before": {"first_pass": [{"stage": "ci", "units": units[:2]}]},
        "after": {"first_pass": [{"stage": "ci", "units": units[2:]}]},
    }
    _add_ci_failure_evidence(weeks)
    assert requests == list(observations)
    result = [unit["ci_failure_evidence"] for unit in units]
    assert [index for index, row in enumerate(result) if "jobs" in row] == [1, 2, 3, 4, 5, 6]
    assert "rerun_comparison_missing" in result[6]
    assert result[0]["first_run_url"] == result[-1]["first_run_url"] == "first"
    assert result[0]["excluded"] != result[-1]["excluded"]


def test_missing_results_flow_to_week_output(dataset: Any, capsys: pytest.CaptureFixture[str]) -> None:
    rows = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    quality = [item for row in rows if row.get("kind") == "cost-metrics-week" for item in row["first_pass"]]
    assert quality
    assert {row["stage"] for row in quality} == {"review", "final-verification", "ci"}
    assert all(row["unknown_count"] > 0 and row["observed_count"] == 0 for row in quality)


def test_default_codex_roots_count_archived_delegate(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, codex, notes = dataset
    monkeypatch.setenv("CODEX_HOME", str(codex))
    archive = codex / "archived_sessions"
    archive.mkdir()
    child = next(codex.glob("2026/10/06/rollout-child-*.jsonl"))
    child.rename(archive / child.name)
    arguments = [
        "--",
        "--since",
        "2026-10-05",
        "--until",
        "2026-10-12",
        "--claude-projects-dir",
        str(claude),
        "--private-notes",
        str(notes),
    ]
    assert run_script.dispatch(argparse.Namespace(script_name="cost-metrics", script_args=arguments)) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows[-1]["unresolved_delegate_count"] == 0
    assert rows[-1]["by_runtime"]["codex"]["oldest_record_at"] is not None
    assert rows[-1]["scan_roots"]["codex"] == str((codex / "sessions").resolve())
    assert rows[-1]["scan_roots"]["codex_archive"] == str(archive.resolve())


def test_ci_failure_evidence_counts_earlier_success_only_as_comparison(monkeypatch: pytest.MonkeyPatch) -> None:
    base = {
        "repository": "example/project",
        "commit": "a" * 40,
        "workflow_id": 6,
        "head_branch": "develop",
        "head_repository_id": 31,
        "event": "push",
    }
    first = "https://github.com/example/project/actions/runs/100"
    retry = "https://github.com/example/project/actions/runs/200"
    other_repo = "https://github.com/example/other/actions/runs/300"
    requested: list[tuple[str, bool]] = []

    def collect(url: str, *, metadata_only: bool = False) -> dict[str, Any]:
        requested.append((url, metadata_only))
        if url == first:
            return {**base, "run_number": 4}
        assert url == retry
        return {**base, "run_number": 5, "jobs": [{"job": "tests"}]}

    monkeypatch.setattr(cost_metrics, "collect_ci_failure", collect)
    earlier = {"ci_success_url": first, "first_outcome": "success"}
    failure: dict[str, Any] = {"run_url": retry, "first_outcome": "failure"}
    other = {"ci_success_url": other_repo, "first_outcome": "success"}
    _add_ci_failure_evidence({"week": {"first_pass": [{"stage": "ci", "units": [earlier, failure, other]}]}})
    assert requested == [(retry, False), (first, True)]
    assert earlier == other == {"first_outcome": "success"}
    assert failure["ci_failure_evidence"]["first_run_url"] == first
    assert "jobs" not in failure["ci_failure_evidence"]


@pytest.mark.parametrize(
    ("candidate", "failure", "missing"),
    [
        ({"head_repository_id": None}, {}, True),
        ({"head_repository_id": None, "head_branch": "other"}, {}, False),
        ({"head_repository_id": None, "run_number": 6}, {}, False),
        ({}, {"head_repository_id": None}, True),
        ({"missing": "照会不能"}, {}, True),
    ],
)
def test_ci_partial_identity_only_marks_plausible_earlier_run(
    monkeypatch: pytest.MonkeyPatch,
    candidate: dict[str, Any],
    failure: dict[str, Any],
    missing: bool,
) -> None:
    identity = {
        "repository": "example/project",
        "commit": "a" * 40,
        "workflow_id": 6,
        "head_branch": "develop",
        "head_repository_id": 31,
        "event": "push",
    }
    prior = "https://github.com/example/project/actions/runs/100"
    current = "https://github.com/example/project/actions/runs/200"

    def collect(url: str, *, metadata_only: bool = False) -> dict[str, Any]:
        if url == prior:
            assert metadata_only
            return candidate if "missing" in candidate else {**identity, "run_number": 4, **candidate}
        assert url == current and not metadata_only
        return {**identity, "run_number": 5, "jobs": [{"job": "tests"}], **failure}

    monkeypatch.setattr(cost_metrics, "collect_ci_failure", collect)
    unit = {"run_url": current, "first_outcome": "failure"}
    _add_ci_failure_evidence(
        {"week": {"first_pass": [{"stage": "ci", "units": [{"ci_success_url": prior, "first_outcome": "success"}, unit]}]}}
    )
    assert ("rerun_comparison_missing" in unit["ci_failure_evidence"]) is missing
    assert "jobs" in unit["ci_failure_evidence"]
