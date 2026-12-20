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
import session_ci_first_runs
from agent_toolkit._atk import run_script
from agent_toolkit._testing.session_evidence_support import write_jsonl
from cost_metrics import _new_week, _queue_metrics, _week, first_pass_metrics
from cost_metrics_test import _claude, _codex, _commit, _run
from cost_metrics_test import _dataset as _dataset


def _run_in_process(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], *period: str) -> list[dict[str, Any]]:
    claude, codex, repo = map(str, dataset)
    assert (
        cost_metrics.main(["--claude-projects-dir", claude, "--codex-sessions-dir", codex, "--private-notes", repo, *period])
        == 0
    )
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def _github_runs(monkeypatch: pytest.MonkeyPatch, runs: list[dict[str, Any]], attempts: dict[int, Any]) -> list[str]:
    calls: list[str] = []

    def github(endpoint: str, *, paginate: bool = False) -> Any:
        calls.append(endpoint)
        if "/attempts/1" in endpoint:
            return attempts[int(endpoint.split("/runs/")[1].split("/")[0])]
        assert not paginate and "repos/example/project/actions/runs?event=push" in endpoint
        return {"total_count": len(runs), "workflow_runs": runs if endpoint.endswith("&page=1") else []}

    monkeypatch.setattr(session_ci_first_runs, "_github", github)
    monkeypatch.setattr(
        cost_metrics.config_settings, "repository_settings", lambda **_kwargs: {"github.com/example/project": {}}
    )
    return calls


def _github_run(run_id: int, created_at: str, **fields: Any) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": "CI",
        "workflow_id": 7,
        "run_number": run_id,
        "run_attempt": 1,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "head_sha": "b" * 40,
        "head_branch": "main",
        "head_repository": {"id": 31},
        "created_at": created_at,
        **fields,
    }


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


def test_ci_period_leaves_failed_list_unsettled(
    dataset: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _github_runs(monkeypatch, [_github_run(42, "2026-10-06T12:00:00+00:00", workflow_id=None)], {})
    original = session_ci_first_runs._github

    def github(endpoint: str, *, paginate: bool = False) -> Any:
        if endpoint.startswith("repos/unavailable/project/"):
            raise OSError("一覧の照会失敗")
        return original(endpoint, paginate=paginate)

    monkeypatch.setattr(session_ci_first_runs, "_github", github)
    monkeypatch.setattr(
        cost_metrics.config_settings,
        "repository_settings",
        lambda **_kwargs: {"github.com/example/project": {}, "github.com/unavailable/project": {}},
    )
    rows = _run_in_process(
        dataset, capsys, "--previous-since", "2026-10-01", "--since", "2026-10-05", "--until", "2026-10-12", "--only", "ci"
    )
    (shared,) = [row for row in rows if row["kind"] == "cost-metrics-ci-comparison-coverage"]
    assert shared["affected_repository_count"] == 1 and shared["issues"][0]["repository"] == "unavailable/project"
    previous, current = [row for row in rows if row["kind"] == "cost-metrics-ci-period"]
    assert previous["first_failure_count"] is previous["rerun_comparison_missing_count"] is None
    assert current["first_failure_count"] is None and current["rerun_comparison_missing_count"] == 1
    assert current["first_failures"] == [] and current["session_coverage"]["by_runtime"] is not None
    assert shared["issues"] == rows[-1]["ci_runs"]["issues"]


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
            "atk run-script wait-ci -- --write-baseline /before --repo example/project --ref refs/heads/main "
            "--source-ref HEAD --sha " + "b" * 40,
            "[wait_ci] baseline保存: /before (0件)",
        ),
        ("first", "atk run-script wait-ci -- --baseline /before", f"CI: completed/failure {url}"),
        ("retry", "atk run-script wait-ci -- --baseline /before", f"CI: completed/success {url}"),
        (
            "unlinked",
            "atk run-script wait-ci -- --wait-sha " + "a" * 40,
            "CI: completed/success https://github.com/other/project/actions/runs/9",
        ),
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

    def collect(run_url: str, **_kwargs: Any) -> dict[str, Any]:
        calls.append(run_url)
        return {"commit": "b" * 40, "jobs": [{"job": "unit-tests", "steps": ["pytest"]}]}

    monkeypatch.setattr(session_ci_failure_evidence, "collect", collect)
    github = _github_runs(
        monkeypatch,
        [
            _github_run(21, "2026-10-06T12:00:00Z", run_attempt=2),
            _github_run(22, "2026-10-07T00:00:00Z", head_sha="d" * 40),
        ],
        {21: {"run_attempt": 1, "status": "completed", "conclusion": "failure"}},
    )
    period = ("--since", "2026-10-05", "--until", "2026-10-12")
    ordinary = _run(dataset, capsys, *period)[0]
    assert not calls and not github
    assert all(item["stage"] != "ci" for item in ordinary["first_pass"])
    with_evidence = _run(dataset, capsys, *period, "--ci-failure-evidence")[0]
    ci_groups = [item for item in with_evidence["first_pass"] if item["stage"] == "ci"]
    units = {unit["run_url"]: unit for item in ci_groups for unit in item["units"]}
    assert calls == [url]
    failed = units[url]
    assert (failed["first_outcome"], failed["latest_outcome"], failed["attempts"]) == ("failure", "success", 2)
    assert failed["ci_failure_evidence"]["jobs"] == [{"job": "unit-tests", "steps": ["pytest"]}]
    assert failed["source"].startswith("codex:") and failed["review_tables"] == ["one.exec-review.tsv"]
    unlinked = units["https://github.com/example/project/actions/runs/22"]
    assert (unlinked["first_outcome"], unlinked["source"], unlinked["review_tables"]) == ("success", None, [])
    assert all("ci_observations" not in item for item in ci_groups)

    calls.clear()
    monkeypatch.setattr(cost_metrics, "collect_ci_failure", collect)
    claude_root, codex_root, notes = map(str, dataset)
    assert (
        cost_metrics.main(
            [
                "--claude-projects-dir",
                claude_root,
                "--codex-sessions-dir",
                codex_root,
                "--private-notes",
                notes,
                *period,
                "--only",
                "ci",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    only = [json.loads(line) for line in captured.out.splitlines()]
    assert calls == [url]
    assert next(row for row in only if row["kind"] == "cost-metrics-week")["first_pass"] == ci_groups
    summary = next(row for row in only if row["kind"] == "cost-metrics-ci-period")
    assert summary["first_failure_count"] == 1
    assert summary["first_failures"] == [{"work": failed["work"], "run_url": url, "latest_outcome": "success"}]
    assert "証拠を取得中" in captured.err
    assert only[-1]["ci_runs"] == {"repositories": ["example/project"], "lookback_days": 7, "issues": []}


def test_mcp_only_uses_same_window_and_coverage(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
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

    for since, until, count, unmatched_ends in (
        ("2026-10-05", "2026-10-12", 2, 0),
        ("2026-10-12", "2026-10-19", 1, 1),
    ):
        period = ("--since", since, "--until", until)
        full = _run(dataset, capsys, *period)
        only = _run_in_process(dataset, capsys, *period, "--only", "mcp")
        assert only[0] == next(row for row in full if row["kind"] == "cost-metrics-mcp-tool-call")
        assert only[0]["count"] == count
        for key in ("since", "until", "mcp_tool_calls"):
            assert only[-1][key] == full[-1][key]
        assert only[-1]["mcp_tool_calls"]["malformed_rows"] == 1
        assert only[-1]["mcp_tool_calls"]["ends_without_in_period_start"] == unmatched_ends


def test_mcp_period_uses_individual_latencies_and_separates_versions(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    log = cost_metrics.state_paths.state_dir() / cost_metrics.tool_call_metrics.FILE_NAME
    records = []
    for call, elapsed in enumerate([200, *range(1, 21), 1, None]):
        day = 5 if call == 0 else 12
        base = {"tool": "wait", "version": "1" if call < 21 else "2", "instance_id": "fixture", "call_id": call}
        records.append({**base, "phase": "start", "timestamp": f"2026-10-{day:02}T01:00:00+00:00"})
        if elapsed is not None:
            outcome = {0: "invalid_input", 1: "unexpected_error", 2: "quota_exhausted"}.get(call, "success")
            records.append(
                {
                    **base,
                    "phase": "end",
                    "timestamp": f"2026-10-{day:02}T01:00:01+00:00",
                    "result": outcome,
                    "elapsed_ms": elapsed,
                    "input_error": "missing_required" if call == 0 else None,
                }
            )
    write_jsonl(log, records)
    rows = _run_in_process(
        dataset, capsys, "--only", "mcp", "--since", "2026-10-05T00:00:00+00:00", "--until", "2026-10-19T00:00:00+00:00"
    )
    first, second = [row for row in rows if row["kind"] == "cost-metrics-mcp-period"]
    assert (first["version"], first["count"], first["latency_count"], first["median_ms"], first["p95_ms"]) == (
        "1",
        21,
        21,
        11,
        20,
    )
    assert (
        first["input_errors"]["missing_required"]
        == first["results"]["unexpected_error"]
        == first["results"]["quota_exhausted"]
        == 1
    )
    assert (second["version"], second["count"], second["latency_count"], second["median_ms"], second["results"]["unknown"]) == (
        "2",
        2,
        1,
        1,
        1,
    )


@pytest.mark.parametrize("other", ["--batch-observation", "--ci-failure-evidence"])
def test_only_mode_rejects_conflicting_switch(other: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cost_metrics.main(["--only", "ci", other, "--since", "2026-10-05"])
    assert error.value.code == 2
    stderr = capsys.readouterr().err
    assert "--only" in stderr and other in stderr and "併用できません" in stderr


def test_ci_first_runs_in_continued_session_are_attributed_in_each_period(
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
                        "content": [
                            {"type": "tool_use", "id": call, "name": "Bash", "input": {"command": "atk run-script wait-ci"}}
                        ],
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
    _github_runs(
        monkeypatch,
        [
            _github_run(1, "2026-10-06T03:00:00Z", conclusion="failure"),
            _github_run(2, "2026-10-12T00:00:00Z", conclusion="failure", head_sha="c" * 40),
        ],
        {},
    )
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
        for mode in [("--ci-failure-evidence",), ("--only", "ci")]:
            monkeypatch.setattr(session_ci_failure_evidence, "collect", lambda _url, **_kwargs: {"jobs": []})
            monkeypatch.setattr(cost_metrics, "collect_ci_failure", lambda _url, **_kwargs: {"jobs": []})
            rows = _run(dataset, capsys, "--since", since, "--until", until, *mode)
            groups = [g for row in rows if row["kind"] == "cost-metrics-week" for g in row["first_pass"] if g["stage"] == "ci"]
            units = [unit for group in groups for unit in group["units"]]
            assert [unit["run_url"] for unit in units] == [f"{base}{run}"]
            assert units[0]["first_outcome"] == "failure" and units[0]["source"].startswith("claude:parent:")
            assert sum(group["observed_count"] for group in groups) == 1
            found.append(units)
        assert found[0] == found[1]
        baseline.append(rows)

    rows = _run_in_process(
        dataset, capsys, "--only", "ci", "--previous-since", periods[0][0], "--since", later, "--until", periods[1][1]
    )
    for index, period in enumerate(("previous", "current")):
        details = [
            {k: v for k, v in row.items() if k != "period"}
            for row in rows
            if row.get("period") == period and row["kind"] != "cost-metrics-ci-period"
        ]
        expected = [row for row in baseline[index] if row["kind"] != "cost-metrics-ci-period"]
        assert details == expected
    coverage = {
        row["period"]: row["by_runtime"]["claude"]["unreadable_record_count"]
        for row in rows
        if row["kind"] == "cost-metrics-coverage"
    }
    assert coverage == {"previous": 1, "current": 0}
    assert rows[-1]["since"] == datetime.datetime.fromisoformat(later).astimezone().isoformat()
    assert rows[-1]["until"] == datetime.datetime.fromisoformat(periods[1][1]).astimezone().isoformat()


@pytest.mark.parametrize("repo", ["ak110/dotfiles", "example/project"])
def test_ci_period_reuses_completed_failures(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, repo: str
) -> None:
    run = _github_run(21, "2026-10-06T12:00:00Z", conclusion="failure")
    base = f"repos/{repo}/actions/runs/21"
    jobs_url = f"{base}/attempts/1/jobs?per_page=100"
    artifacts_url = f"{base}/artifacts?per_page=100"
    calls = []
    jobs = [
        {
            "name": name,
            "id": index,
            "head_sha": run["head_sha"],
            "started_at": run["created_at"],
            "completed_at": "2026-10-06T12:01:00Z",
            "conclusion": "failure",
            "steps": [{"name": step, "conclusion": "failure"}],
        }
        for index, (name, step) in enumerate(
            [("browser-e2e (1/4)", "Browser tests"), ("test-linux", "必須checkの全実行結果確認")], 1
        )
    ]

    def github(endpoint: str, *, paginate: bool = False) -> Any:
        if paginate:
            calls.append(endpoint)
            if endpoint == artifacts_url:
                return [{"artifacts": [], "total_count": 0}]
            assert endpoint == jobs_url
            return [{"jobs": jobs, "total_count": len(jobs)}]
        if "/attempts/1" in endpoint:
            return run
        assert f"repos/{repo}/actions/runs?event=push" in endpoint
        return {"total_count": 1, "workflow_runs": [run] if endpoint.endswith("&page=1") else []}

    monkeypatch.setattr(cost_metrics.config_settings, "repository_settings", lambda **_kwargs: {f"github.com/{repo}": {}})
    monkeypatch.setattr(session_ci_first_runs, "_github", github)
    monkeypatch.setattr(session_ci_failure_evidence, "_github", github)
    monkeypatch.setattr(session_ci_failure_evidence, "_hook_configuration", lambda *_: {})
    outputs = []
    for expected_hits in (0, 1):
        claude, codex, notes = map(str, dataset)
        args = ["--claude-projects-dir", claude, "--codex-sessions-dir", codex, "--private-notes", notes]
        assert cost_metrics.main([*args, "--only", "ci", "--since", "2026-10-05", "--until", "2026-10-12"]) == 0
        captured = capsys.readouterr()
        assert f"保存から {expected_hits} 件" in captured.err
        rows = [json.loads(line) for line in captured.out.splitlines()]
        outputs.append([row for row in rows if row["kind"] in ("cost-metrics-week", "cost-metrics-ci-period")])
    assert outputs[0] == outputs[1]
    assert calls == ([jobs_url, artifacts_url] if repo == "ak110/dotfiles" else [jobs_url])
    summary = next(row for row in outputs[1] if row["kind"] == "cost-metrics-ci-period")
    assert len(summary["first_failures"]) == 1
    week = next(row for row in outputs[1] if row["kind"] == "cost-metrics-week")
    unit = next(group for group in week["first_pass"] if group["stage"] == "ci")["units"][0]
    assert unit["ci_failure_evidence"]["jobs"][0]["job"] == "browser-e2e (1/4)"
