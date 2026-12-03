"""正式なrun/CI結果の収集と初回失敗の保持を確認する。"""

import datetime
import json
from pathlib import Path
from typing import Any

import pytest
from session_evidence_extract import _CollectedRecord, _Record
from session_quality_metrics import collect_quality_events, first_pass_metrics


def _record(line: int, entry: dict[str, Any]) -> _Record:
    return _Record(line, json.dumps(entry), entry)


def _family(outputs: list[tuple[str, str]]) -> list[_CollectedRecord]:
    records = []
    for index, (command, output) in enumerate(outputs):
        stamp = f"2026-11-01T00:{index:02}:00+00:00"
        records.extend(
            [
                _record(
                    index * 2 + 1,
                    {
                        "timestamp": stamp,
                        "cwd": "/repo",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "tool_use", "id": str(index), "name": "Bash", "input": {"command": command}}],
                        },
                    },
                ),
                _record(
                    index * 2 + 2,
                    {
                        "timestamp": stamp,
                        "message": {
                            "role": "user",
                            "content": [{"type": "tool_result", "tool_use_id": str(index), "content": output}],
                        },
                    },
                ),
            ]
        )
    return [_CollectedRecord("claude:lane", Path("lane.jsonl"), records, "claude", None, None, None, "main")]


_REVIEW_ONE = "11111111-1111-4111-8111-111111111111"
_REVIEW_TWO = "22222222-2222-4222-8222-222222222222"


def _with_checkout(family: list[_CollectedRecord], *reviews: tuple[str, str, str]) -> list[_CollectedRecord]:
    for session, repository, branch in reviews:
        checkout = _record(
            1,
            {
                "type": "session_meta",
                "payload": {"cwd": "/repo", "git": {"branch": branch, "repository_url": repository}},
            },
        )
        family.append(
            _CollectedRecord(
                f"codex:{session}",
                Path(f"rollout-{session}.jsonl"),
                [checkout],
                "codex",
                family[0].record_id,
                None,
                None,
                "session",
            )
        )
    return family


def _review_route(session: str, plan: str, sha: str) -> list[tuple[str, str]]:
    command, body = _approved_review(sha)
    return [
        (
            "agents_server start "
            + json.dumps(
                {"subagent_md_path": "exec-review", "extra_params": {"計画": f"/plans/{plan}.md"}}, ensure_ascii=False
            ),
            json.dumps({"session_id": session}),
        ),
        (command, f"本文開始: session_id={session}\n{body}本文終了: session_id={session}\n"),
    ]


def _metrics(outputs: list[tuple[str, str]], *, checkout: bool = False) -> list[dict[str, Any]]:
    family = _family(outputs)
    if checkout:
        _with_checkout(family, (_REVIEW_ONE, "git@github.com:example/project.git", "main"))
    return first_pass_metrics(
        collect_quality_events(family, "process-wi"),
        datetime.datetime(2026, 10, 1, tzinfo=datetime.UTC),
        datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC),
    )


def test_final_run_failure_is_not_replaced_by_later_success() -> None:
    """正式show-runの失敗と次の成功を同じ作業の履歴として渡す。"""
    failed: dict[str, Any] = {
        "run_id": "first",
        "meta": {
            "argv": ["run", "--no-fix", "source.py"],
            "cwd": "/repo",
            "version": "1",
            "commands": ["pytest"],
            "exit_code": 1,
        },
        "commands": [{"command": "pytest", "status": "failed"}],
    }
    passed = {
        **failed,
        "meta": {**failed["meta"], "exit_code": 0},
        "run_id": "second",
        "commands": [{"command": "pytest", "status": "succeeded"}],
    }
    rows = _metrics(
        [
            ("atk review-table show /plans/one.exec-review.tsv", ""),
            ("pyfltr show-run first", json.dumps(failed)),
            ("pyfltr show-run second", json.dumps({"output": json.dumps(passed)})),
            ("pyfltr show-run second", json.dumps(passed)),
        ]
    )
    row = next(row for row in rows if row["stage"] == "final-verification")
    assert row["observed_count"] == 1
    assert row["first_success_count"] == 0
    assert row["unresolved_count"] == 0
    assert row["units"][0]["attempts"] == 2
    assert row["units"][0]["environment"]["cwd"] == "/repo"


def _approved_review(sha: str) -> tuple[str, str]:
    return (
        "atk agents wait",
        f"状態: completed\nレビューHEAD: {sha}\n未解決の指摘数: 0\n読者別探索: {{}}\n"
        f"レビュー開始時点: {'d' * 40}\n前回確認版の開始時点: なし\n前回確認版HEAD: なし\n"
        "work.md 完成条件1: 達成 — 根拠: test PASSED\n",
    )


def test_ci_polling_and_rerun_do_not_erase_first_failure() -> None:
    rows = _metrics(
        [
            ("atk review-table show /plans/one.exec-review.tsv", ""),
            *_review_route(_REVIEW_ONE, "one", "a" * 40),
            (
                "wait-ci --write-baseline /before --repo example/project --ref refs/heads/main --source-ref HEAD --sha "
                + "a" * 40,
                "[wait_ci] baseline保存: /before (0件)",
            ),
            ("wait-ci --baseline /before", "CI: completed/failure https://github.com/example/project/actions/runs/1"),
            ("wait-ci --baseline /before", "CI: completed/failure https://github.com/example/project/actions/runs/1"),
            ("wait-ci --baseline /before", "CI: completed/success https://github.com/example/project/actions/runs/1"),
        ],
        checkout=True,
    )
    row = next(row for row in rows if row["stage"] == "ci")
    assert row["first_success_count"] == 0
    assert row["observed_count"] == 1
    assert row["unresolved_count"] == 0
    assert row["units"][0]["attempts"] == 1


def test_missing_verdict_and_focal_run_are_unknown() -> None:
    focal = {
        "run_id": "focal",
        "meta": {"argv": ["run", "--no-fix", "--no-always-targets"]},
        "commands": [{"command": "pytest", "status": "succeeded"}],
    }
    rows = _metrics([("pyfltr show-run focal", json.dumps(focal))])
    assert {row["stage"] for row in rows} == {"review", "final-verification", "ci"}
    assert all(row["observed_count"] == 0 and row["first_success_ratio"] is None and row["unknown_count"] == 1 for row in rows)


def test_formal_review_requires_initial_verdict_and_condition_evidence() -> None:
    header = (
        "状態: completed\nレビューHEAD: "
        + "a" * 40
        + "\n未解決の指摘数: 0\n読者別探索: {}\nレビュー開始時点: "
        + "b" * 40
        + "\n前回確認版の開始時点: なし\n前回確認版HEAD: なし\n"
    )
    good = next(
        row
        for row in _metrics([("atk agents wait", header + "完成条件1: 達成 — 根拠: 保存試験成功\n")])
        if row["stage"] == "review"
    )
    assert good["first_success_count"] == 1
    unknown = next(row for row in _metrics([("atk agents wait", header + "完成条件1: 根拠不足\n")]) if row["stage"] == "review")
    assert unknown["unknown_count"] == 1


def test_formal_original_and_quoted_status_are_not_confused(tmp_path: Path) -> None:
    header = (
        "状態: completed\nレビューHEAD: "
        + "a" * 40
        + "\n未解決の指摘数: 0\n読者別探索: {}\nレビュー開始時点: "
        + "b" * 40
        + "\n前回確認版の開始時点: なし\n前回確認版HEAD: なし\n"
    )
    original = tmp_path / "verdict.md"
    original.write_text(header + "work.md 原文要求1「未達と根拠不足を区別する」: 達成 — 根拠: 判定の試験\n", encoding="utf-8")
    row = next(
        row for row in _metrics([("atk agents wait", f"状態: completed\n正式原本: {original}\n")]) if row["stage"] == "review"
    )
    assert row["first_success_count"] == 1


def test_codex_yielded_command_keeps_review_result_identity() -> None:
    """Codexの開始/回収をまたぐ結果も、元の公開待機操作へ対応付ける。"""
    header = (
        "状態: completed\nレビューHEAD: "
        + "a" * 40
        + "\n未解決の指摘数: 0\n読者別探索: {}\nレビュー開始時点: "
        + "b" * 40
        + "\n前回確認版の開始時点: なし\n前回確認版HEAD: なし\n"
    )
    payloads = [
        {
            "type": "custom_tool_call",
            "name": "functions.exec",
            "call_id": "start",
            "input": 'text(await tools.exec_command({cmd:"atk agents wait"}))',
        },
        {"type": "custom_tool_call_output", "call_id": "start", "output": json.dumps({"session_id": 13, "output": ""})},
        {
            "type": "custom_tool_call",
            "name": "functions.exec",
            "call_id": "finish",
            "input": 'text(await tools.write_stdin({session_id:13,chars:""}))',
        },
        {
            "type": "custom_tool_call_output",
            "call_id": "finish",
            "output": json.dumps({"exit_code": 0, "output": header + "完成条件1: 達成 — 根拠: 保存試験成功\n"}),
        },
    ]
    records = [
        _record(index + 1, {"timestamp": "2026-11-01T00:00:00+00:00", "payload": payload})
        for index, payload in enumerate(payloads)
    ]
    family = [_CollectedRecord("codex:lane", Path("rollout.jsonl"), records, "codex", None, None, None, "main")]
    row = next(
        row
        for row in first_pass_metrics(
            collect_quality_events(family, "process-wi"),
            datetime.datetime(2026, 10, 1, tzinfo=datetime.UTC),
            datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC),
        )
        if row["stage"] == "review"
    )
    assert row["observed_count"] == row["first_success_count"] == 1


def test_malformed_command_results_remain_unknown() -> None:
    shown = {
        "run_id": "broken",
        "meta": {"argv": ["run", "--no-fix"], "cwd": "/repo"},
        "commands": [{"command": "pytest", "status": "succeeded"}, "invalid"],
    }
    row = next(row for row in _metrics([("pyfltr show-run broken", json.dumps(shown))]) if row["stage"] == "final-verification")
    assert row["unknown_count"] == 1
    assert row["observed_count"] == 0


@pytest.mark.parametrize("status,exit_code", [("succeeded", 0), ("skipped", 0), ("succeeded", 1)])
def test_public_jsonl_run_preserves_completion_status(status: str, exit_code: int) -> None:
    meta = {
        "kind": "meta",
        "run_id": "jsonl",
        "argv": ["run", "--no-fix"],
        "cwd": "/repo",
        "exit_code": exit_code,
        "commands": ["pytest"],
    }
    command = {"kind": "command", "command": "pytest", "status": status}
    body = "\n".join(json.dumps(row) for row in (meta, command))
    row = next(
        row
        for row in _metrics(
            [
                ("atk review-table show /plans/one.exec-review.tsv", ""),
                ("pyfltr show-run jsonl", json.dumps({"output": body})),
            ]
        )
        if row["stage"] == "final-verification"
    )
    assert row["first_success_count"] == int(status == "succeeded" and exit_code == 0)
    assert row["not_performed_count"] == int(status == "skipped")


def test_filtered_run_output_cannot_prove_all_commands_succeeded() -> None:
    shown = {
        "run_id": "filtered",
        "meta": {"argv": ["run", "--no-fix"], "cwd": "/repo", "commands": ["pytest", "ruff-check"], "exit_code": 0},
        "commands": [{"command": "pytest", "status": "succeeded"}],
    }
    row = next(
        row
        for row in _metrics(
            [
                ("atk review-table show /plans/one.exec-review.tsv", ""),
                ("pyfltr show-run filtered --commands pytest", json.dumps(shown)),
            ]
        )
        if row["stage"] == "final-verification"
    )
    assert row["unknown_count"] == 1
    assert row["observed_count"] == 0


def test_independent_initial_reviews_and_revision_chain_are_separate_units() -> None:

    def verdict(head: str, findings: int, previous: str | None = None) -> str:
        return (
            f"状態: completed\nレビューHEAD: {head * 40}\n未解決の指摘数: {findings}\n"
            f"読者別探索: {{}}\nレビュー開始時点: {'d' * 40}\n"
            f"前回確認版の開始時点: {'d' * 40 if previous else 'なし'}\n"
            f"前回確認版HEAD: {previous * 40 if previous else 'なし'}\n"
            "work.md 完成条件1: 達成 — 根拠: test PASSED\n"
        )

    rows = _metrics(
        [("atk agents wait", verdict("a", 1)), ("atk agents wait", verdict("b", 0, "a")), ("atk agents wait", verdict("c", 0))]
    )
    row = next(row for row in rows if row["stage"] == "review")
    assert row["observed_count"] == 2
    assert row["first_success_count"] == 1
    assert row["first_success_ratio"] == 0.5
    assert row["unresolved_count"] == 0
    assert sorted(unit["attempts"] for unit in row["units"]) == [1, 2]
    assert sorted(unit["correction_count"] for unit in row["units"]) == [0, 1]
    assert all(unit["scope_change_count"] == 0 for unit in row["units"])


def test_explicit_tables_keep_independent_work_and_findings_separate() -> None:
    header = (
        "状態: completed\nレビューHEAD: "
        + "a" * 40
        + "\n未解決の指摘数: 0\n読者別探索: {}\nレビュー開始時点: "
        + "b" * 40
        + "\n前回確認版の開始時点: なし\n前回確認版HEAD: なし\n完成条件1: 達成 — 根拠: 試験\n"
    )
    rows = _metrics(
        [
            ("atk review-table show /plans/one.exec-review.tsv", ""),
            ("atk agents wait", header),
            ("atk review-table show /plans/two.exec-review.tsv", ""),
            ("atk agents wait", header.replace("未解決の指摘数: 0", "未解決の指摘数: 1")),
        ]
    )
    row = next(row for row in rows if row["stage"] == "review")
    assert row["observed_count"] == 2 and row["first_success_count"] == 1
    assert [unit["review_tables"] for unit in row["units"]] == [["one.exec-review.tsv"], ["two.exec-review.tsv"]]


def test_unlinked_runs_do_not_guess_logical_work_from_parent_session() -> None:
    shown = {
        "run_id": "unlinked",
        "meta": {"argv": ["run", "--no-fix"], "cwd": "/repo", "commands": ["pytest"], "exit_code": 0},
        "commands": [{"command": "pytest", "status": "succeeded"}],
    }
    row = next(
        row for row in _metrics([("pyfltr show-run unlinked", json.dumps(shown))]) if row["stage"] == "final-verification"
    )
    assert row["observed_count"] == 0 and row["unknown_count"] == 1


def test_added_requirement_is_a_new_verdict_without_erasing_initial_failure() -> None:
    """同じHEADでも契約追加後の正式再判定を数え、初回不足と修正版数を区別する。"""
    first = (
        f"状態: completed\nレビューHEAD: {'a' * 40}\n未解決の指摘数: 0\n読者別探索: {{}}\n"
        f"レビュー開始時点: {'d' * 40}\n前回確認版の開始時点: なし\n前回確認版HEAD: なし\n"
        "work.md 完成条件1: 未達 — 根拠: 初回不足\n"
    )
    revised = first.replace("前回確認版の開始時点: なし", f"前回確認版の開始時点: {'d' * 40}")
    revised = revised.replace("前回確認版HEAD: なし", f"前回確認版HEAD: {'a' * 40}")
    revised = revised.replace("未達 — 根拠: 初回不足", "達成 — 根拠: 修正確認") + "work.md 完成条件2: 達成 — 根拠: 範囲追加\n"
    row = next(
        row
        for row in _metrics([("atk agents wait", first), ("atk agents wait", revised), ("atk agents wait", revised)])
        if row["stage"] == "review"
    )
    assert row["observed_count"] == 1 and row["first_success_count"] == 0 and row["unresolved_count"] == 0
    assert row["units"][0]["attempts"] == 2
    assert row["units"][0]["scope_change_count"] == 1
    assert row["units"][0]["correction_count"] == 0


@pytest.mark.parametrize(
    "forms", [("original", "original"), ("inline", "original"), ("missing", "original"), ("original", "missing")]
)
@pytest.mark.parametrize("table_mapping", [False, True])
def test_wait_keeps_each_original_or_missing_review(tmp_path: Path, forms: tuple[str, str], table_mapping: bool) -> None:
    """同じ待機の正式原本・本文・取得不能を各作業へ保持し、成功だけの分母へ縮めない。"""
    bodies = []
    outputs = []
    for index, form in enumerate(forms):
        head = ("a" if table_mapping else "ab"[index]) * 40
        session = f"{index + 1:08d}-1111-1111-1111-111111111111"
        if table_mapping:
            outputs.append(
                (f"agents_server start extra_params=/plans/{index}.exec-review.tsv", json.dumps({"session_id": session}))
            )
        verdict = (
            f"状態: completed\nレビューHEAD: {head}\n未解決の指摘数: {index}\n読者別探索: {{}}\n"
            f"レビュー開始時点: {'d' * 40}\n前回確認版の開始時点: なし\n前回確認版HEAD: なし\n"
            "work.md 完成条件1: 達成 — 根拠: test PASSED\n"
        )
        path = tmp_path / f"review-{index}.md"
        if form == "original":
            path.write_text(verdict, encoding="utf-8")
        content = verdict if form == "inline" else f"状態: completed\n正式原本: {path}\n"
        bodies.append(f"本文開始: session_id={session}\n{content}本文終了: session_id={session}\n")
    outputs.append(("atk agents wait", "".join(bodies)))
    row = next(row for row in _metrics(outputs) if row["stage"] == "review")
    assert row["observed_count"] == sum(form != "missing" for form in forms)
    assert row["first_success_count"] == int(forms[0] != "missing")
    assert row["unknown_count"] == int("missing" in forms)
    assert row["unresolved_count"] == 1 + int(forms[0] == "missing")


def test_codex_wait_output_preserves_observation_and_wait_start_context() -> None:
    url = "https://github.com/example/project/actions/runs/"
    result = json.dumps({"type": "CommandExecution", "aggregated_output": json.dumps(f"Log\nCI: completed/success {url}1\n")})
    family = _family(
        [
            ("atk review-table show /plans/one.exec-review.tsv", ""),
            *_review_route(_REVIEW_ONE, "one", "a" * 40),
            (
                "wait-ci --write-baseline /one --repo example/project --ref refs/heads/main --source-ref HEAD --sha "
                + "a" * 40,
                "[wait_ci] baseline保存: /one (0件)",
            ),
            ("wait-ci --baseline /one", '{"session_id": 408}'),
            ("atk review-table show /plans/two.exec-review.tsv", ""),
            *_review_route(_REVIEW_TWO, "two", "b" * 40),
            ("write_stdin({session_id: 408})", result),
            (
                "wait-ci --write-baseline /two --repo example/project --ref refs/heads/main --source-ref HEAD --sha "
                + "b" * 40,
                "[wait_ci] baseline保存: /two (0件)",
            ),
            ("wait-ci --baseline /two", f"CI: completed/success {url}1"),
            ("wait-ci --baseline /two", f"CI: completed/failure {url}2"),
            ("wait-ci --baseline /two", f"CI: completed/success {url}3"),
        ]
    )
    events = collect_quality_events(
        _with_checkout(
            family,
            (_REVIEW_ONE, "git@github.com:example/project.git", "main"),
            (_REVIEW_TWO, "https://github.com/example/project.git", "main"),
        ),
        "process-wi",
    )
    ci_events = [event for event in events if event["stage"] == "ci"]
    assert [(e["work"], e["identity"], e["source"]) for e in ci_events] == [
        ("table:one.exec-review.tsv:CI", f"{url}1", "claude:lane:18"),
        ("table:two.exec-review.tsv:CI", f"{url}2", "claude:lane:24"),
        ("table:two.exec-review.tsv:CI", f"{url}3", "claude:lane:26"),
    ]
    ci = next(
        row
        for row in first_pass_metrics(
            events,
            datetime.datetime(2026, 10, 1, tzinfo=datetime.UTC),
            datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC),
            include_ci_success_urls=True,
        )
        if row["stage"] == "ci"
    )
    one, two = ci["units"]
    assert (one["first_outcome"], one["ci_success_url"], one["attempts"]) == ("success", f"{url}1", 1)
    assert (two["first_outcome"], two["run_url"], two["attempts"]) == ("failure", f"{url}2", 2)
    assert "run_url" not in one and "ci_success_url" not in two

    unlinked = next(
        event for event in collect_quality_events(_family([("atk wait-ci", result)]), "process-wi") if event["stage"] == "ci"
    )
    assert (unlinked["identity"], unlinked["outcome"], unlinked["source"]) == (f"{url}1", "unknown", "claude:lane:2")
    assert unlinked["observed_outcome"] == "success"


def test_unattributed_ci_observations_do_not_change_other_stage_population() -> None:
    base = "https://github.com/example/project/actions/runs/"
    visible = "CI: completed/success "
    raw = json.dumps({"type": "CommandExecution", "aggregated_output": f"{visible}{base}1\n{visible}{base}2"})
    root = _family([("atk wait-ci", f"{visible}{base}1")])[0]
    child = _family(
        [
            ("atk review-table show /plans/stale.exec-review.tsv", ""),
            ("wait-ci --wait-sha " + "f" * 40 + " --repo example/project", raw),
            ("atk wait-ci", raw),
        ]
    )[0]._replace(record_id="claude:child")
    since = datetime.datetime(2026, 10, 1, tzinfo=datetime.UTC)
    until = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
    original = first_pass_metrics(collect_quality_events([root], "process-wi"), since, until)
    updated = first_pass_metrics(collect_quality_events([root, child], "process-wi"), since, until)
    assert [r for r in original if r["stage"] != "ci"] == [r for r in updated if r["stage"] != "ci"]
    ci = next(r for r in updated if r["stage"] == "ci")
    units = ci["units"]
    assert ci["observed_count"] == 0
    assert all("run_url" not in unit and "ci_success_url" not in unit for unit in units)
    observations = sorted((item["url"], item["outcome"], item["source"]) for item in ci["ci_observations"])
    assert observations == [(f"{base}1", "success", "claude:lane:2"), (f"{base}2", "success", "claude:child:4")]


@pytest.mark.parametrize(
    ("repo", "ref", "sha", "checkout", "expected"),
    [
        ("example/project", "main", "a", True, "success"),
        ("example/project", "main", "a", False, "unknown"),
        ("example/other", "main", "a", True, "unknown"),
        ("example/project", "other", "a", True, "unknown"),
        ("example/project", "main", "b", True, "unknown"),
    ],
)
def test_ci_baseline_requires_recorded_checkout(repo: str, ref: str, sha: str, checkout: bool, expected: str) -> None:
    url = f"https://github.com/{repo}/actions/runs/1"
    family = _family(
        [
            ("atk review-table show /plans/reviewed.exec-review.tsv", ""),
            *_review_route(_REVIEW_ONE, "reviewed", "a" * 40),
            (
                f"wait-ci --write-baseline /before --repo {repo} --ref refs/heads/{ref} --source-ref HEAD --sha " + sha * 40,
                "[wait_ci] baseline保存: /before (0件)",
            ),
            ("wait-ci --baseline /before", f"CI: completed/success {url}"),
        ]
    )
    if checkout:
        _with_checkout(family, (_REVIEW_ONE, "git@github.com:example/project.git", "main"))
    events = collect_quality_events(family, "process-wi")
    observation = next(row for row in events if row["stage"] == "ci")
    assert (observation["identity"], observation["outcome"], observation["observed_outcome"]) == (url, expected, "success")


@pytest.mark.parametrize(
    ("review_repo", "explicit_plan", "async_start", "expected"),
    [
        ("example/a", True, False, "success"),
        ("example/a", True, True, "success"),
        ("example/b", True, False, "unknown"),
        ("example/a", False, False, "unknown"),
    ],
)
def test_ci_scope_belongs_to_the_launched_reviewer_not_the_waiting_parent(
    review_repo: str, explicit_plan: bool, async_start: bool, expected: str
) -> None:
    url = "https://github.com/example/a/actions/runs/1"
    launch, result = _review_route(_REVIEW_ONE, "work", "a" * 40)
    if not explicit_plan:
        launch = (launch[0].replace(', "extra_params": {"計画": "/plans/work.md"}', ""), launch[1])
    launches = [launch]
    if async_start:
        request = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        launches = [
            (
                "agents_server start_submit "
                + json.dumps({"request_id": request, "arguments": json.loads(launch[0].removeprefix("agents_server start "))}),
                json.dumps({"request_id": request, "request_status": "pending"}),
            ),
            ("agents_server start_status " + json.dumps({"request_id": request}), launch[1]),
        ]
    family = _family(
        [
            ("atk review-table show /plans/work.exec-review.tsv", ""),
            *launches,
            result,
            (
                "wait-ci --write-baseline /before --repo example/a --ref refs/heads/main --source-ref HEAD --sha " + "a" * 40,
                "[wait_ci] baseline保存: /before (0件)",
            ),
            ("wait-ci --baseline /before", f"CI: completed/success {url}"),
        ]
    )
    parent = family[0]
    parent.records.insert(
        0,
        _record(
            0,
            {
                "type": "session_meta",
                "payload": {"cwd": "/repo", "git": {"branch": "main", "repository_url": "https://github.com/example/a.git"}},
            },
        ),
    )
    _with_checkout(family, (_REVIEW_ONE, f"https://github.com/{review_repo}.git", "main"))
    result_event = next(row for row in collect_quality_events(family, "process-wi") if row["stage"] == "ci")
    assert (result_event["identity"], result_event["outcome"], result_event["observed_outcome"]) == (url, expected, "success")


@pytest.mark.parametrize(
    ("compound", "two_results", "repo", "expected", "extraneous"),
    [
        (False, False, "a", "success", ""),
        (False, False, "b", "unknown", ""),
        (False, True, "a", "unknown", ""),
        (True, True, "b", "unknown", ""),
        (True, False, "b", "unknown", ""),
        (False, False, "b", "unknown", "comment"),
        (False, False, "b", "unknown", "unused"),
    ],
)
def test_ci_wait_does_not_assign_one_plan_to_multiple_codex_launches(
    compound: bool, two_results: bool, repo: str, expected: str, extraneous: str
) -> None:
    plan, result = _review_route(_REVIEW_ONE, "work", "a" * 40)
    other = _approved_review("a" * 40)[1]
    launch = f"tools.mcp__agents_server__start({plan[0].removeprefix('agents_server start ')})"
    if compound:
        launch = f"""Promise.all([{launch}, tools.mcp__agents_server__start({{subagent_md_path:"exec-review"}})])"""
    preceding = ""
    if extraneous:
        embedded = plan[0].removeprefix("agents_server start ")
        preceding = f"// {embedded}\n" if extraneous == "comment" else f"const unused = {embedded};\n"
        launch = 'tools.mcp__agents_server__start({subagent_md_path:"exec-review",extra_params:{"レビュー基準":"WI"}})'
    result_ids = [_REVIEW_ONE, _REVIEW_TWO] if two_results else [_REVIEW_TWO] if compound or extraneous else [_REVIEW_ONE]
    start_output = json.dumps([{"session_id": session} for session in result_ids])
    result_text = result[1]
    if _REVIEW_TWO in result_ids:
        result_text += f"本文開始: session_id={_REVIEW_TWO}\n{other}本文終了: session_id={_REVIEW_TWO}\n"
    url = f"https://github.com/example/{repo}/actions/runs/1"
    family = _family(
        [
            ("", ""),
            (result[0], result_text),
            (
                f"wait-ci --write-baseline /before --repo example/{repo} --ref refs/heads/main --source-ref HEAD --sha "
                + "a" * 40,
                "[wait_ci] baseline保存: /before (0件)",
            ),
            ("wait-ci --baseline /before", f"CI: completed/success {url}"),
        ]
    )
    parent = family[0]
    stamp = "2026-11-01T00:00:00+00:00"
    for index, payload in enumerate(
        (
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "outer",
                "input": f"{preceding}text(await {launch});",
            },
            {"type": "custom_tool_call_output", "call_id": "outer", "output": start_output},
        )
    ):
        parent.records[index] = _record(index + 1, {"type": "response_item", "timestamp": stamp, "payload": payload})
    _with_checkout(
        family,
        (_REVIEW_ONE, "https://github.com/example/a.git", "main"),
        (_REVIEW_TWO, "https://github.com/example/b.git", "main"),
    )
    observed = next(row for row in collect_quality_events(family, "process-wi") if row["stage"] == "ci")
    assert (observed["identity"], observed["outcome"], observed["observed_outcome"]) == (url, expected, "success")
