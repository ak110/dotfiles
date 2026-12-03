from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
from typing import Any

import cost_metrics
import pytest
import session_ci_failure_evidence
from agent_toolkit._atk import run_script
from agent_toolkit._testing.session_evidence_support import write_jsonl
from cost_metrics import _add_ci_failure_evidence, _new_week, _queue_metrics, _week, first_pass_metrics
from cost_metrics_test import _claude, _codex, _commit, _run
from cost_metrics_test import _dataset as _dataset


def _run_in_process(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], *period: str) -> list[dict[str, Any]]:
    claude, codex, repo = map(str, dataset)
    assert (
        cost_metrics.main(["--claude-projects-dir", claude, "--codex-sessions-dir", codex, "--private-notes", repo, *period])
        == 0
    )
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_review_metrics_exec_review_only(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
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
    pyfltr: allow-comment
    """
    label = "担当の記録:"
    _claude, _codex, repo = dataset
    table = repo / "plans/ci/check.exec-review.tsv"
    rows = [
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


def test_first_pass_preserves_failure_and_period() -> None:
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
    _, codex, _ = dataset
    time = "2026-10-06T12:00:00+00:00"
    url = "https://github.com/example/project/actions/runs/21"
    entries = _codex(time, "publisher")
    entries[0]["payload"].update(
        {"cwd": "/repo", "git": {"branch": "main", "repository_url": "https://github.com/example/project.git"}}
    )
    child_id = "33333333-3333-4333-8333-333333333333"
    child = _codex(time, child_id)
    child[0]["payload"].update(entries[0]["payload"] | {"id": child_id})
    write_jsonl(codex / f"2026/10/06/rollout-reviewer-{child_id}.jsonl", child)
    calls_and_results = (
        ("table", "atk review-table show /plans/one.exec-review.tsv", ""),
        (
            "review-start",
            "agents_server start "
            + json.dumps({"subagent_md_path": "exec-review", "計画": "/plans/one.md"}, ensure_ascii=False),
            json.dumps({"session_id": child_id}),
        ),
        (
            "formal-review",
            "atk agents wait",
            f"本文開始: session_id={child_id}\n状態: completed\nレビューHEAD: {'b' * 40}\n未解決の指摘数: 0\n読者別探索: {{}}\n"
            f"レビュー開始時点: {'c' * 40}\n前回確認版の開始時点: なし\n前回確認版HEAD: なし\n"
            f"work.md 完成条件1: 達成 — 根拠: test PASSED\n本文終了: session_id={child_id}\n",
        ),
        (
            "baseline",
            "wait-ci --write-baseline /before --repo example/project --ref refs/heads/main --source-ref HEAD --sha " + "b" * 40,
            "[wait_ci] baseline保存: /before (0件)",
        ),
        ("first", "wait-ci --baseline /before", f"CI: completed/failure {url}"),
        ("retry", "wait-ci --baseline /before", f"CI: completed/success {url}"),
        ("unlinked", "wait-ci --wait-sha " + "a" * 40, "CI: completed/success https://github.com/other/project/actions/runs/9"),
    )
    for second, (call_id, command, result) in enumerate(calls_and_results, 1):
        stamp = f"2026-10-06T12:00:0{second}+00:00"
        entries.extend(
            (
                {
                    "timestamp": stamp,
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "mcp__agents_server__start" if call_id == "review-start" else "exec_command",
                        "call_id": call_id,
                        "arguments": json.dumps(
                            {"subagent_md_path": "exec-review", "extra_params": {"計画": "/plans/one.md"}}
                            if call_id == "review-start"
                            else {"cmd": command, "workdir": "/repo"},
                            ensure_ascii=False,
                        ),
                    },
                },
                {
                    "timestamp": stamp,
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": call_id, "output": result},
                },
            )
        )
    write_jsonl(codex / "2026/10/06/rollout-publisher.jsonl", entries)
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

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("CI専用集計が対象外の記録を読んだ")

    calls.clear()
    monkeypatch.setattr(cost_metrics, "_queue_metrics", forbidden)
    monkeypatch.setattr(cost_metrics, "measure_mcp_tool_calls", forbidden)
    monkeypatch.setattr(cost_metrics.session_cost, "estimate_family", forbidden)
    monkeypatch.setattr(cost_metrics, "collect_ci_failure", collect)
    only = _run_in_process(dataset, capsys, *period, "--only", "ci")[0]
    assert calls == [url]
    assert only["first_pass"] == [group for group in with_evidence["first_pass"] if group["stage"] == "ci"]
    ci_group = next(group for group in only["first_pass"] if "ci_observations" in group)
    assert ci_group["ci_observations"][0]["url"] == "https://github.com/other/project/actions/runs/9"
    assert ci_group["observed_count"] == 1
    unlinked = next(unit for unit in ci_group["units"] if unit["first_outcome"] == "unknown")
    assert "run_url" not in unlinked and "ci_success_url" not in unlinked


def test_mcp_only_uses_same_window_and_coverage_without_reading_other_inputs(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    log = cost_metrics.state_paths.state_dir() / cost_metrics.tool_call_metrics.FILE_NAME
    base = {"tool": "wait", "version": "2", "instance_id": "fixture"}
    records = []
    for phase, call, timestamp in (
        ("start", 1, "2026-10-05T00:00:00"),
        ("end", 1, "2026-10-05T00:00:01"),
        ("start", 2, "2026-10-11T23:59:59"),
        ("end", 2, "2026-10-12T00:00:00"),
        ("start", 3, "2026-10-12T00:00:00"),
        ("end", 3, "2026-10-12T00:00:01"),
    ):
        records.append(
            {
                **base,
                "timestamp": datetime.datetime.fromisoformat(timestamp).astimezone().isoformat(),
                "phase": phase,
                "call_id": call,
                "result": "success",
                "elapsed_ms": 12,
            }
        )
    write_jsonl(log, records)
    with log.open("a", encoding="utf-8") as stream:
        stream.write("invalid\n")

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("MCP専用集計が対象外の記録を読んだ")

    for since, until, count, unmatched_ends in (
        ("2026-10-05", "2026-10-12", 2, 0),
        ("2026-10-12", "2026-10-19", 1, 1),
    ):
        period = ("--since", since, "--until", until)
        full = _run(dataset, capsys, *period)
        with monkeypatch.context() as guard:
            guard.setattr(cost_metrics, "_scan_sessions", forbidden)
            guard.setattr(cost_metrics, "_queue_metrics", forbidden)
            only = _run_in_process(dataset, capsys, *period, "--only", "mcp")
        assert only[0] == next(row for row in full if row["kind"] == "cost-metrics-mcp-tool-call")
        assert only[0]["count"] == count
        for key in ("since", "until", "mcp_tool_calls"):
            assert only[-1][key] == full[-1][key]
        assert only[-1]["mcp_tool_calls"]["malformed_rows"] == 1
        assert only[-1]["mcp_tool_calls"]["ends_without_in_period_start"] == unmatched_ends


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


@pytest.mark.parametrize("other", ["--batch-observation", "--ci-failure-evidence"])
def test_only_mode_conflict_explains_which_switch_to_keep(other: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cost_metrics.main(["--only", "ci", other, "--since", "2026-10-05"])
    assert error.value.code == 2
    stderr = capsys.readouterr().err
    assert "次の操作:" in stderr
    for option in ("--only mcp", "--only ci", "--ci-failure-evidence", "--batch-observation"):
        assert option in stderr


def test_unattributed_ci_in_continued_session_is_visible_in_each_period(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, _, _ = dataset
    start = "2026-10-06T12:00:00+09:00"
    later = "2026-10-12T00:00:00+09:00"
    entries = _claude(start)
    base = "https://github.com/example/project/actions/runs/"
    for index, (stamp, run) in enumerate(((start, 1), (later, 1), (later, 2)), 1):
        call = str(index)
        entries.extend(
            (
                {
                    "timestamp": stamp,
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "id": call, "name": "Bash", "input": {"command": "wait-ci"}}],
                    },
                },
                {
                    "timestamp": stamp,
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": call, "content": f"CI: completed/failure {base}{run}"}
                        ],
                    },
                },
            )
        )
    write_jsonl(claude / "project-a" / "parent.jsonl", entries)
    periods = (
        ("2026-10-05T00:00:00+09:00", "2026-10-11T23:59:59.999999+09:00", 1),
        (later, "2026-10-19T00:00:00+09:00", 2),
    )
    damaged = claude / "one-broken-record.jsonl"
    damaged.write_text("not JSON\n", encoding="utf-8")
    before_later = datetime.datetime.fromisoformat(periods[0][1]).timestamp()
    os.utime(damaged, (before_later, before_later))
    baseline = []
    for since, until, run in periods:
        found = []
        for mode in [(), ("--only", "ci")]:
            rows = _run(dataset, capsys, "--since", since, "--until", until, *mode)
            groups = [g for row in rows if row["kind"] == "cost-metrics-week" for g in row["first_pass"] if g["stage"] == "ci"]
            assert not any(g["observed_count"] for g in groups)
            observed = [item for group in groups for item in group.get("ci_observations", [])]
            assert [item["url"] for item in observed] == [f"{base}{run}"]
            assert observed[0]["outcome"] == "failure" and observed[0]["source"].startswith("claude:parent:")
            found.append(observed)
        assert found[0] == found[1]
        baseline.append(rows)

    scan = cost_metrics._scan_sessions
    read = cost_metrics._load_records
    seen = {"scan": 0, "parent": 0}

    def scan_once(*args, **kwargs):
        seen["scan"] += 1
        return scan(*args, **kwargs)

    def read_once(path):
        if Path(path).name == "parent.jsonl":
            seen["parent"] += 1
        return read(path)

    monkeypatch.setattr(cost_metrics, "_scan_sessions", scan_once)
    monkeypatch.setattr(cost_metrics, "_load_records", read_once)
    rows = _run_in_process(
        dataset, capsys, "--only", "ci", "--previous-since", periods[0][0], "--since", later, "--until", periods[1][1]
    )
    assert seen == {"scan": 1, "parent": 1}
    for index, period in enumerate(("previous", "current")):
        assert [{k: v for k, v in row.items() if k != "period"} for row in rows if row["period"] == period] == baseline[index]
    coverage = {
        row["period"]: row["by_runtime"]["claude"]["unreadable_record_count"]
        for row in rows
        if row["kind"] == "cost-metrics-coverage"
    }
    assert coverage == {"previous": 1, "current": 0}
    assert rows[-1]["since"] == later
    assert rows[-1]["until"] == periods[1][1]
