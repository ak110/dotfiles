# pylint: disable=protected-access

import datetime
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from pyfltr.command import execution_slot

from agent_toolkit._agents_server import progress_evidence, progress_evidence_lifecycle, progress_findings
from agent_toolkit._atk.config_settings import ConfiguredRepository
from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, RepositorySnapshot
from agent_toolkit._atk.wi.readiness import ReadinessResult
from agent_toolkit._common import progress_service_load, service_load
from agent_toolkit._common.session_registry import LaunchInfo, ResumeInfo
from agent_toolkit._hooks import notice, progress_self_check
from agent_toolkit._plan import locations, owner_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process


def test_transfer_reconciles_contract_decision_with_end_and_receipt(tmp_path):
    target = "github.com/example/foo"
    wi = "20261129-022850-001.md"
    previous, successor = "prior-session", "next-session"
    source = tmp_path / "work-contract.md"

    def write(**decision):
        row = {"対象": target, "WI": wi, "旧担当": previous, **decision}
        source.write_text(f"## 完遂事項\n\n- 移管: {json.dumps(row, ensure_ascii=False)}\n\n## 守る制約\n", encoding="utf-8")

    def details():
        return progress_self_check.transfers(tmp_path, assigned, frozenset({target}), 1800.0)

    assigned = progress_evidence.Assignments(complete=True, live_sessions=frozenset({previous}))
    write(**{"新担当": None})
    assert "未実行" in details()[0]
    write(**{"新担当": successor, "再確認時刻": "1970-01-01T01:00:00+00:00", "待機理由": "既存の正式検証が終了するまで"})
    assert "待機中" in details()[0]
    write(**{"新担当": successor})
    assigned.live_sessions = frozenset({previous, successor})
    assert "起動受付のみ" in details()[0]
    assigned.receipts.add((successor, target, wi))
    assert "旧担当の終了待ち" in details()[0]
    assigned.terminal_sessions.add(previous)
    assigned.live_sessions = frozenset({successor})
    assert not details()
    assigned.terminal_sessions.clear()
    assigned.receipts.clear()
    assigned.live_sessions = None
    assert "根拠未確認" in details()[0]


def test_elapsed_uses_wi_clock_and_adoption_history_for_same_target(tmp_path):
    names = tuple(f"20261129-000000-{index:03}.md" for index in range(1, 8))
    target = "github.com/example/foo"
    starts = dict(zip(names[:4], (3000.0, 1500.0, 2500.0, 3500.0), strict=True))

    def adopted(name):
        stamp = datetime.datetime.fromtimestamp(starts[name] + 600, datetime.UTC).isoformat()
        return Path(name), target, f"## 処理結果\n\n- 処理日時: {stamp}", "adopted", "awi"

    snapshot = RepositorySnapshot(
        ConfiguredRepository(target, tmp_path, tmp_path / ".git"),
        (
            *(adopted(name) for name in names[:3]),
            *((Path(name), target, "", "processing", "awi") for name in (names[3], names[4], names[6])),
            (Path(names[5]), target, "", "inbox", "awi"),
        ),
        ReadinessResult(ready=names[3:]),
        tmp_path,
    )
    result = progress_self_check.time_overruns(snapshot, starts, {(target, names[4]): 3200.0, (target, names[5]): 1.0}, 4000.0)
    assert result == (((names[4], 800.0, 600.0, 3, True), (names[5], 3999.0, 600.0, 3, True)), (names[6],))
    assert progress_self_check.time_overruns(snapshot, None, {}, 4000.0) is None


def test_overrun_warning_lists_only_the_top_wis(tmp_path, monkeypatch):
    repo = ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    names = [f"20261129-022850-{index:03}.md" for index in range(1, 21)]
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args: progress_evidence.Assignments(complete=True))
    overdue = tuple((name, 10000.0 + index * 60, 600.0, 3, False) for index, name in enumerate(names))
    monkeypatch.setattr(progress_findings, "time_overruns", lambda *_args, **_kwargs: (overdue, ()))
    scope = RepositorySnapshot(
        repo,
        tuple((Path(name), repo.key, "", "processing", "awi") for name in names),
        ReadinessResult(),
        tmp_path,
    )
    result = progress_self_check._point_text("fixture", ProgressWiSnapshot((), (scope,), (repo,)), 90000.0, {})
    assert "見込み超過: 20件（例 " in result
    assert names[-1] in result
    assert names[-2] not in result
    assert names[0] not in result
    assert "progress-check-detail" in result


def test_progress_shows_open_capacity_only_when_a_ready_unassigned_wi_exists(tmp_path, monkeypatch):
    repo = ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    names = [f"20261129-022850-{index:03}.md" for index in range(1, 23)]
    assigned = progress_evidence.Assignments(complete=True)
    assigned.targets.add(repo.key)
    for session, wi in zip(("lane-01", "lane-02"), names, strict=False):
        assigned.wis.add((repo.key, wi))
        assigned.receipts.add((session, repo.key, wi))
        assigned.lane_worktrees[(repo.key, session)] = tmp_path
    assigned.selection.update((repo.key, name) for name in names[:-1])
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args: assigned)

    def point(*, can_start, full=False):
        candidates = (*names[:19], names[-1]) if full else names if can_start else names[:-1]
        scope = RepositorySnapshot(
            repo,
            tuple((Path(name), repo.key, "", "inbox", "awi") for name in names),
            ReadinessResult(ready=tuple(candidates), internal_dependency_waits=() if can_start else (names[-1],)),
            tmp_path,
        )
        snapshot = ProgressWiSnapshot((), (scope,), (repo,))
        return progress_self_check._point_text("fixture", snapshot, 4000.0, {})

    result = point(can_start=True)
    assert "処理可能な担当なし: 1件（例 " in result
    assert names[-1] in result
    assert "書込対象" not in result
    assert "追加配分は未確定" in result
    assigned.writes.update({(repo.key, name): frozenset({name}) for name in names})
    assert "配分可能" in point(can_start=True)
    assigned.writes[(repo.key, names[-1])] = frozenset({names[0]})
    assert "配分可能" not in point(can_start=True)
    assert "上限を使用中" in point(can_start=True, full=True)
    assert "処理可能な担当なし:" not in point(can_start=False)


@pytest.mark.parametrize(
    ("status", "result", "message"),
    [
        (0, {"wrapper_exit_code": 0}, None),
        (7, {"wrapper_exit_code": 7}, "統合検証が失敗"),
        (124, {"wrapper_exit_code": 124, "timed_out": True}, "統合検証が時間切れ"),
        (7, {"wrapper_exit_code": 7, "git_head": "b" * 40}, "統合検証の結果未確認"),
        (7, None, "統合検証の結果未確認"),
        (None, None, "統合検証の結果未確認"),
    ],
)
def test_verification_uses_current_owned_record(tmp_path, status, result, message):
    head = "a" * 40
    path = tmp_path / "record.json"
    if result is not None:
        path.write_text(json.dumps({"git_head": head, **result}), encoding="utf-8")
    receipt = {"record_path": str(path), "child_exit_code": status}
    if status is not None:
        receipt["wrapper_exit_code"] = status
    record = {"integration": {"phase": "verified", "new_head": head, "results": {"verification-project-0": receipt}}}
    assert progress_evidence._verification_failure(record, tmp_path) == ((head, message) if message else None)


@pytest.mark.usefixtures("leaf_git_commands")
def test_unpushed_integration_uses_tracking_ref_not_old_selection_mark(tmp_path):
    worktree = git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", origin=str(tmp_path / "remote"), commit_message="先行公開"
    )
    ref = "refs/remotes/origin/main"
    git_repository.run_git(worktree, "update-ref", ref, "HEAD")
    git_repository.run_git(worktree, "branch", "--set-upstream-to=origin/main", "main")
    git_repository.run_git(worktree, "commit", "--allow-empty", "-m", "新しい統合")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    repo = ConfiguredRepository("github.com/example/foo", worktree, worktree / ".git")
    scope = RepositorySnapshot(repo, (), ReadinessResult(), tmp_path)
    old, new = "20261129-022850-001.md", "20261129-022850-002.md"
    assigned = progress_evidence.Assignments(
        integrated_marks={(repo.key, old), (repo.key, new)}, integrations={(repo.key, new): (head, "main")}
    )

    assert progress_evidence_lifecycle.awaiting_push(scope, assigned, frozenset({old, new})) == (new,)
    git_repository.run_git(worktree, "update-ref", ref, "HEAD")
    assert not progress_evidence_lifecycle.awaiting_push(scope, assigned, frozenset({old, new}))


@pytest.mark.usefixtures("leaf_git_commands")
def test_review_health_uses_current_review_result_not_predecessor(tmp_path, monkeypatch):
    worktree = git_repository.init_repository(tmp_path / "repo", commit_message="レビュー対象")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    root = tmp_path / "agent"
    root.mkdir()
    formal = root / "formal-review.md"
    formal.write_text(f"レビューHEAD: {head}\n未解決の指摘数: 1\n", encoding="utf-8")
    monkeypatch.setattr("agent_toolkit._atk.managed_temp.find_session_temp", lambda _session: root)
    current_lane = ("github.com/example/foo", "lane-01")
    assigned = progress_evidence.Assignments(lane_worktrees={current_lane: worktree})

    def record(
        stamp, *, round_number, active=False, source=formal, followups=(), body=None, kind="初回レビュー", handoff=False
    ):
        turn = 1 + len(followups)
        info = ResumeInfo(
            "codex",
            str(worktree),
            None,
            None,
            "review",
            "delegate",
            turn,
            "running" if active else "completed",
            LaunchInfo(
                prompt="以前の観測を使う。\n## 前任からの引き継ぎ\n" if handoff else "",
                followup_prompts=followups,
                final_responses=((turn, body if body is not None else f"状態: completed\n正式原本: {source}"),),
            ),
            session_updated_at=datetime.datetime.fromtimestamp(stamp, datetime.UTC).isoformat(),
        )
        progress_evidence_lifecycle.read_review(
            assigned, "reviewer", info, {"対象HEAD": head, "round": round_number, "レビュー種別": kind}, active, 4000.0
        )

    record(1000.0, round_number="1")
    assert not progress_evidence_lifecycle.review_problems(assigned)
    record(2000.0, round_number="6")
    assert not progress_evidence_lifecycle.review_problems(assigned)
    record(2050.0, round_number="6", handoff=True)
    assert not progress_evidence_lifecycle.review_problems(assigned)
    record(2100.0, active=True, round_number="7")
    assert not progress_evidence_lifecycle.review_problems(assigned)

    git_repository.run_git(worktree, "commit", "--allow-empty", "-m", "再レビュー対象")
    latest = git_repository.git_output(worktree, "rev-parse", "HEAD")
    recheck = root / "review-arbitrary-name.md"
    recheck.write_text(f"レビューHEAD: {latest}\n未解決の指摘数: 1\n", encoding="utf-8")
    record(2200.0, round_number="6", source=recheck, followups=("再レビューせよ\nround: 7",))
    assert progress_evidence_lifecycle.review_problems(assigned) == ((*current_lane, "実行レビュー第7回の未解決1件"),)
    record(
        2300.0, round_number="8", body=f"レビューHEAD: {latest}\n未解決の指摘数: 2\n", kind="引き継ぎ再レビュー", handoff=True
    )
    assert progress_evidence_lifecycle.review_problems(assigned) == ((*current_lane, "実行レビュー第8回の未解決2件"),)
    record(2400.0, round_number="8", body=f"レビューHEAD: {head}\n未解決の指摘数: 2\n")
    assert not progress_evidence_lifecycle.review_problems(assigned)


@pytest.mark.parametrize(
    ("same_head", "initial_round", "supplement"),
    [(False, 2, ""), (True, 1, ""), (True, 2, ""), (True, 1, "between"), (True, 1, "after")],
)
def test_review_history_keeps_the_previous_failed_turn(tmp_path, monkeypatch, same_head, initial_round, supplement):
    from agent_toolkit._common import session_record_paths  # pylint: disable=import-outside-toplevel

    first_head = "a" * 40
    final_head = first_head if same_head else "b" * 40
    failed = f"レビューHEAD: {first_head}\n未解決の指摘数: 2"
    repeated = same_head and initial_round == 2
    first = failed if repeated else f"レビューHEAD: {first_head}\n未解決の指摘数: 3"
    passed = f"レビューHEAD: {final_head}\n未解決の指摘数: 0"
    record = tmp_path / "review.jsonl"
    monkeypatch.setattr(session_record_paths, "find_codex_records", lambda _session: (record,))

    def entry(stamp, body):
        return (
            json.dumps(
                {
                    "timestamp": stamp,
                    "type": "response_item",
                    "payload": {
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [{"type": "output_text", "text": body}],
                    },
                }
            )
            + "\n"
        )

    record.write_text(
        entry("1970-01-01T00:30:00+00:00", first) + entry("1970-01-01T00:50:00+00:00", failed),
        encoding="utf-8",
    )
    followups = (
        f"再レビューせよ\nround: {initial_round + 1}\n対象HEAD: {first_head}",
        f"再レビューせよ\nround: {initial_round + 2}\n対象HEAD: {final_head}",
    )
    first_turns = ((1, first),) if same_head else ()
    if supplement == "between":
        followups = ("補足: 先ほどの根拠を確認", *followups)
        first_turns += ((2, "根拠を確認した。"),)
    failure_turn = 3 if supplement == "between" else 2
    final_body = passed
    if supplement == "after":
        followups = (*followups[:-1], "補足: 先ほどの結論を再掲")
        final_body = failed
        with record.open("a", encoding="utf-8") as stream:
            stream.write(entry("1970-01-01T01:00:00+00:00", final_body))
    info = ResumeInfo(
        "codex",
        str(tmp_path),
        None,
        None,
        "review",
        "delegate",
        failure_turn + 1,
        "completed",
        LaunchInfo(
            final_responses=first_turns + ((failure_turn, failed), (failure_turn + 1, final_body)),
            followup_prompts=followups,
        ),
        session_updated_at="1970-01-01T01:00:00+00:00",
    )
    assigned = progress_evidence.Assignments()
    review_kind = "引き継ぎ再レビュー" if repeated else "初回レビュー"
    progress_evidence_lifecycle.read_review(
        assigned,
        "review",
        info,
        {"対象HEAD": first_head, "round": str(initial_round), "レビュー種別": review_kind},
        False,
        4000.0,
    )
    expected = {("review", failure_turn): 3000.0}
    if repeated:
        expected[("review", 1)] = 1800.0
    assert assigned.review_failures == expected
    if supplement == "after":
        assert assigned.latest_review[tmp_path] == (3000.0, first_head, "実行レビュー第2回の未解決2件")
    else:
        assert assigned.latest_review[tmp_path] == (3600.0, final_head, None)
    assert not assigned.review_history_missing

    if repeated:
        record.write_text(entry("1970-01-01T00:50:00+00:00", failed), encoding="utf-8")
        missing = progress_evidence.Assignments()
        progress_evidence_lifecycle.read_review(
            missing,
            "review",
            info,
            {"対象HEAD": first_head, "round": str(initial_round), "レビュー種別": review_kind},
            False,
            4000.0,
        )
        assert not missing.review_failures
        assert missing.review_history_missing


@pytest.mark.usefixtures("leaf_git_commands")
def test_current_restart_requires_a_committed_current_boundary(tmp_path):
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="隔離したWIキュー")
    path = notes / "wi.md"
    body = "## 反映後の観測の再開記録\n\n- 再開区分: 再実装へ戻す\n"
    path.write_text(body, encoding="utf-8")
    git_repository.run_git(notes, "add", "--", path.name)
    git_repository.run_git(notes, "commit", "-m", "最新の再開区分を保存")
    boundary = float(git_repository.git_output(notes, "show", "-s", "--format=%ct", "HEAD"))

    assert not progress_self_check.current_restart(notes, path, body, boundary - 1)
    assert progress_self_check.current_restart(notes, path, body, boundary + 1)
    assert not progress_self_check.current_restart(notes, path, "## 別の見出し\n", boundary + 1)


def test_publication_progress_distinguishes_ci_correction_from_interruption(tmp_path):
    assignments = progress_evidence.Assignments()
    correction = "続行できない区分: owner_input\n続行できない理由: CIの修正が必要\nCIの結果: CI修正待ち\n"
    incomplete = "続行できない区分: external_wait\n続行できない理由: CIが未照会\n"
    cases = (
        (1000, 1, correction, None),
        (1100, 2, correction, "公開CIの修正待ち"),
        (1200, 2, incomplete, "公開工程が中断。CI・反映の完了と再開位置を確認する"),
        (1300, 2, "公開完了\n", None),
    )
    for stamp, turn, response, expected in cases:
        info = ResumeInfo(
            "codex",
            str(tmp_path),
            None,
            None,
            "execute",
            "delegate",
            2,
            "completed",
            LaunchInfo(final_responses=((turn, response),)),
            session_updated_at=datetime.datetime.fromtimestamp(stamp, datetime.UTC).isoformat(),
        )
        progress_evidence_lifecycle.record_publication(assignments, info, True, 4000.0)
        assert assignments.publication_results[tmp_path] == (stamp, expected, None)


def test_wi_elapsed_uses_same_target_median_without_write_size_bucketing(tmp_path):
    key = "github.com/example/foo"
    names = [f"20261129-000000-{i:03}.md" for i in range(1, 8)]
    starts = {name: 100.0 if i < 4 else 1000.0 for i, name in enumerate(names)}

    def row(name, age, state):
        stamp = datetime.datetime.fromtimestamp(starts[name] + age, datetime.UTC).isoformat()
        return Path(name), key, f"## 処理結果\n\n- 処理日時: {stamp}", state, "awi"

    records = tuple(row(name, 300 if i < 3 else 1500, "adopted") for i, name in enumerate(names[:4]))
    pending = tuple(row(name, 0, "processing") for name in names[4:])
    scope = RepositorySnapshot(
        ConfiguredRepository(key, tmp_path, tmp_path / ".git"), (*records, *pending), ReadinessResult(), tmp_path
    )
    result = progress_self_check.time_overruns(scope, starts, {}, 1800.0, waiting=frozenset({names[6]}))
    assert result == (((names[4], 800.0, 300.0, 4, False), (names[5], 800.0, 300.0, 4, False)), ())


@pytest.mark.parametrize("occupied", [False, True])
def test_verification_slot_evidence_does_not_claim_a_lane_wait(monkeypatch, occupied):
    monkeypatch.setattr(execution_slot, "slot_count", lambda: 2)
    owners = [SimpleNamespace(is_alive=lambda: True)] * (2 if occupied else 1)
    monkeypatch.setattr(execution_slot, "read_owners", lambda: owners)
    message = progress_self_check._verification_capacity()
    assert ("全2枠の保持を確認" in message) is occupied
    assert ("個別の待機は未確認" in message) is not occupied


def test_owned_plan_assignment_uses_current_related_wis_not_title(tmp_path, monkeypatch):
    monkeypatch.setattr(locations, "working_plans_root", lambda: tmp_path)
    lane = tmp_path / "lane"
    wi = "20261129-111054-001.md"
    unrelated = "20261129-111054-002.md"
    current = tmp_path / "plan.md"
    current.write_text(
        f"---\nlaunch_route: process-wi\ntarget_repo: {lane.as_posix()}\nrelated_wis:\n  - {wi}\n---\n# {unrelated}\n",
        encoding="utf-8",
    )
    owner_records.write_owner_record(current, session_id="root")
    assert progress_evidence._owned_plan_wis("root") == ({lane: {wi}}, False)
    assert progress_evidence._owned_plan_wis("unrelated") == ({}, False)
    current.write_text("# plan", encoding="utf-8")
    assert progress_evidence._owned_plan_wis("root") == ({}, True)


def test_publication_problem_tracks_the_matched_branch_or_reports_unknown(tmp_path, monkeypatch):
    a, b = (
        ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git", branch) for branch in ("develop", "stable")
    )
    snapshot = ProgressWiSnapshot(
        (), tuple(RepositorySnapshot(repo, (), ReadinessResult(), tmp_path) for repo in (a, b)), (a, b)
    )
    head = "a" * 40
    issue = "公開CIの修正待ち"
    assigned = progress_evidence.Assignments(publication_results={tmp_path: (10.0, issue, head)})
    monkeypatch.setattr(
        progress_evidence_lifecycle,
        "_matches_branch_head",
        lambda cwd, branch, oid: (cwd, branch, oid) == (tmp_path, "develop", head),
    )
    assert progress_evidence_lifecycle.publication_problems(snapshot, assigned) == ((a.key, issue),)
    assigned.publication_results[tmp_path] = (10.0, issue, None)
    findings = progress_evidence_lifecycle.publication_problems(snapshot, assigned)
    assert findings == ((f"{a.key}、{b.key}", f"公開結果の系統を未確認（{issue}）"),)


def test_throughput_reads_batched_adoption_and_addition_from_queue_history(tmp_path):
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="隔離したWIキュー")
    files = [notes / f"2026/11/20261129-123000-{n:03}.md" for n in range(1, 4)]
    files[0].parent.mkdir(parents=True)
    for path in files:
        path.write_text("state: processing\n", encoding="utf-8")
    git_repository.run_git(notes, "add", "--", "2026")
    git_repository.run_git(notes, "commit", "-m", "chore: add 3 awi items")
    for path in files[:2]:
        path.write_text("state: adopted\n", encoding="utf-8")
    git_repository.run_git(notes, "commit", "-am", "chore: process 2 entries (adopted)")
    touched = files[-1]
    touched.write_text("state: rejected\n", encoding="utf-8")
    git_repository.run_git(notes, "commit", "-am", "chore: process 1 entry (rejected)")
    now = float(git_repository.git_output(notes, "show", "-s", "--format=%ct", "HEAD"))
    summary = progress_self_check._throughput_history(notes, now)
    assert summary is not None
    additions, adoptions = summary
    assert set(additions) == {path.name for path in files}
    assert set(adoptions) == {path.name for path in files[:2]}


def test_throughput_goal_moves_after_two_consecutive_results():
    first = {"time": 0, "target": ("30", "30", "31", "達成"), "actions": set()}
    second = {"time": 3600, "target": ("30", "30", "30", "達成"), "actions": set()}
    assert progress_self_check._throughput_target([first, second], 7199, 36) == (
        "次回の3時間目標: 36件（前値30件）。",
        "評価間",
    )
    assert progress_self_check._throughput_target([], 7199, 36, previous=3600) == (
        "3時間目標: 過去の評価を取得できないため未確認。",
        "未確認",
    )
    assert progress_self_check._throughput_target([first, second], 7200, 35) == (
        "3時間目標: 36件、前値30件、実績35件、未達。",
        "未達",
    )
    third = {"time": 7200, "target": ("36", "30", "35", "未達"), "actions": {"検証"}}
    fourth = {"time": 10800, "target": ("36", "30", "31", "未達"), "actions": {"割当"}}
    assert progress_self_check._throughput_target([third, fourth], 14400, 30) == (
        "3時間目標: 30件、前値30件、実績30件、達成。",
        "達成",
    )


def test_posttooluse_recovers_the_target_after_initial_collection_failure(tmp_path, monkeypatch):
    from agent_toolkit._atk.wi import listing  # pylint: disable=import-outside-toplevel

    sid = f"self-check-{uuid.uuid4().hex}"
    path = tmp_path / "session.jsonl"
    path.write_text("", encoding="utf-8")
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": str(path)},
        "tool_response": {},
        "session_id": sid,
        "transcript_path": str(path),
    }
    interval = progress_self_check.SELF_CHECK_INTERVAL_SECONDS
    clock = {"now": 10_000.0}
    monkeypatch.setattr(progress_self_check.time, "time", lambda: clock["now"])
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    snapshots = iter((None, None, *([listing.ProgressWiSnapshot((), (), ())] * 5)))
    monkeypatch.setattr(listing, "progress_wi_snapshot", lambda *_args, **_kwargs: next(snapshots))
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args: progress_evidence.Assignments(complete=True))

    def notify(step):
        clock["now"] = 10_000.0 + step * interval
        result = _run_hook_in_process("posttooluse", payload)
        assert result.returncode == 0, result.stderr
        if not result.stdout:
            return ""
        return json.loads(result.stdout)["hookSpecificOutput"].get("additionalContext", "")

    def save(content):
        attachment = {"type": "hook_additional_context", "hookEvent": "PostToolUse", "content": [content]}
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "attachment", "attachment": attachment}, ensure_ascii=False) + "\n")

    assert progress_self_check.SOURCE not in notify(0)
    for check in (1, 2):
        missing = notify(check)
        assert "候補取得なし" in missing
        save(missing)

    recovered = notify(3)
    assert "3時間目標: 30件、前値30件、実績0件、未達。" in recovered
    assert "停滞" in recovered.partition("要打ち手: ")[2]
    save(recovered)
    assert "3時間目標:" not in (early := notify(4))
    save(early)

    original = path.read_text(encoding="utf-8")
    path.write_text("", encoding="utf-8")
    assert "過去の評価を取得できないため未確認" in notify(5)
    path.write_text(original, encoding="utf-8")
    assert "3時間目標: 30件、前値30件、実績0件、未達。" in notify(6)


def test_progress_reports_threshold_boundaries_without_making_missing_history_zero(tmp_path, monkeypatch):
    repo = ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    wi = "20261129-123000-001.md"
    scope = RepositorySnapshot(repo, ((Path(wi), repo.repo_id, "", "inbox", "awi"),), ReadinessResult(ready=(wi,)), tmp_path)
    snapshot = ProgressWiSnapshot((), (scope,), (repo,))
    current = 18000.0
    assigned = progress_evidence.Assignments(complete=True, selection={(repo.key, wi)})
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args: assigned)
    monkeypatch.setattr(progress_self_check, "_throughput_history", lambda *_args: None)
    monkeypatch.setattr(progress_self_check.status_resources, "queue_pressure", lambda _now: (2, 5, 899))
    monkeypatch.setattr(progress_self_check, "_load_pressure", lambda: (7.9, 4))
    point = progress_self_check._point_text("fixture", snapshot, current, {})
    assert "adopted 未確認" in point
    assert "処理可能の残り1件" in point
    assert "要打ち手:" not in point

    monkeypatch.setattr(progress_self_check.status_resources, "queue_pressure", lambda _now: (2, 6, 10))
    monkeypatch.setattr(progress_self_check, "_load_pressure", lambda: (8.0, 4))
    assigned.selection.clear()
    point = progress_self_check._point_text("fixture", snapshot, current, {})
    assert "検証枠の飽和" in point
    assert "CPUの飽和" in point
    assert "担当のいないWI" in point


def test_notice_uses_the_interval_before_reserving_the_next_notice(monkeypatch):
    previous = 2000.0
    state = {progress_self_check.STATE_KEY: {"main": {"started_at": 100.0, "last_notified_at": previous}}}

    def update(_session, apply):
        assert apply(state) is state
        return True

    def see_previous(_session, _actor, _now, context, **_kwargs):
        assert context[progress_self_check.STATE_KEY]["main"]["last_notified_at"] == previous
        return "", "", None

    monkeypatch.setattr(progress_self_check, "update_state", update)
    monkeypatch.setattr(progress_self_check, "is_main_agent_context", lambda *_args: True)
    monkeypatch.setattr(progress_self_check, "is_delegated", lambda *_args: False)
    monkeypatch.setattr(progress_self_check.process_loop_session, "is_identified_process_loop_session", lambda *_args: True)
    monkeypatch.setattr(progress_self_check, "_new_wi_text", see_previous)
    notice.begin_delivery()
    result = progress_self_check.claim_notice({"session_id": "fixture"}, now=4700.0)
    assert result
    entry = state[progress_self_check.STATE_KEY]["main"]
    assert entry["reserved_at"] == 4700.0
    assert entry["last_notified_at"] == previous
    notice.record_delivery(result)
    assert entry["last_notified_at"] == 4700.0
    assert "reservation" not in entry
    assert "reserved_at" not in entry


def test_historical_selection_supplies_size_but_does_not_claim_assignment(tmp_path, monkeypatch):
    from agent_toolkit._common import session_registry  # pylint: disable=import-outside-toplevel

    wi = "20261129-022850-001.md"
    key = "github.com/example/foo"
    common = tmp_path / ".git"
    old = progress_evidence._LaneSelection(
        common,
        frozenset({wi}),
        frozenset(),
        frozenset(),
        {wi: 1200.0},
        {},
        None,
    )
    new = progress_evidence._LaneSelection(common, frozenset(), frozenset(), frozenset(), {}, {}, None)
    old_info = ResumeInfo(
        "codex",
        str(tmp_path),
        None,
        None,
        "execute",
        "delegate",
        1,
        "completed",
        LaunchInfo(task_role="exec.subagent.md"),
    )
    live_info = ResumeInfo(
        "codex",
        str(tmp_path),
        None,
        None,
        "execute",
        "delegate",
        1,
        "running",
        LaunchInfo(task_role="exec.subagent.md"),
    )
    records = {
        "old": session_registry.SessionResolution(
            session_registry.Resolution.TERMINAL, resume_info=old_info, owner_root_session_id="root"
        ),
        "new": SimpleNamespace(
            state=session_registry.Resolution.RUNNING,
            resume_info=live_info,
            handoff_info=None,
            live_executors=(SimpleNamespace(pid=1),),
            resume_pending=False,
            owner_root_session_id="root",
        ),
    }
    monkeypatch.setattr(session_registry, "resolve", records.__getitem__)
    monkeypatch.setattr(progress_evidence, "_current_lane", lambda info, *_args: old if info is old_info else new)
    assigned = progress_evidence.Assignments(complete=True)
    scan = progress_evidence._AssignmentScan(
        assigned,
        "root",
        {"new": None},
        {wi: [(tmp_path, common, key)]},
        3600,
        lambda *_args: None,
        target_keys=((common, key),),
    )
    record = {"owner_agent_id": "main"}
    progress_evidence._assigned_session(scan, "old", record, tmp_path)
    progress_evidence._assigned_session(scan, "new", record, tmp_path)

    assert assigned.selection == set()
    assert assigned.for_wi(key, wi) is False
    assert assigned.selected_by[(key, wi)] == 1200.0
    assert assigned.lane_pending == {(key, "new"): set()}


def test_compact_progress_notice_stays_within_budget_and_detail_script_returns_all(tmp_path, monkeypatch, capsys):
    from agent_toolkit import atk  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import listing  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.formatters import NewWorkItem  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common import session_state  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks import delivered_repost_gate, notice_text, output_budget  # pylint: disable=import-outside-toplevel

    sid = str(uuid.uuid4())
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    for key in ("AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_DELEGATED_SESSION"):
        monkeypatch.delenv(key, raising=False)
    contract = tmp_path / "work-contract.md"
    contract.write_text(
        "## 完遂事項\n" + "- 未処理の是正: " + ("長い是正の原文" * 150 + "\n- 未処理の是正: ") * 19 + "最後の是正\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(progress_self_check.work_contract, "record_path", lambda _sid: contract)
    monkeypatch.setattr(progress_self_check.work_contract, "length_notice", lambda *_args: "")
    monkeypatch.setattr(progress_self_check.lane_cleanup, "repository_at", lambda _path: tmp_path)
    monkeypatch.setattr(progress_self_check.lane_records, "list_resources", lambda: {"records": [], "errors": []})
    monkeypatch.setattr(
        progress_self_check.lane_cleanup,
        "classify_orphans",
        lambda *_args, **_kwargs: [
            {
                "worktree": f"/{index}-" + "長すぎる作業ツリー" * 30,
                "removable": bool(index % 2),
                "reason": "長すぎる保持理由" * 40,
                "age_seconds": 86_401,
            }
            for index in range(20)
        ],
    )
    # 18:42の通知の区間4〜9。時刻・世代・プロセスだけを試験用に置き換える。pyfltr: allow-comment
    measured = (
        (301, 3215, 10, 32.40, 1_419_185, 8_694, 5_324_615_428, 175_721_725),
        (301, 7516, 10, 29.08, 675_426, 8_052, 2_245_170_605, 227_008_777),
        (300, 8398, 10, 29.39, 1_057_574, 9_096, 3_815_526_135, 212_853_374),
        (301, 7727, 9, 30.74, 1_854_477, 24_231, 6_876_152_501, 185_536_885),
        (300, 3810, 8, 18.93, 1_445_812, 77_156, 5_381_673_717, 132_319_672),
        (300, 3397, 9, 20.52, 1_690_479, 240_457, 5_460_236_274, 317_120_572),
    )
    load_windows = [
        service_load.Window(
            sequence=i + 4,
            started_at=100 + i * 300,
            ended_at=100 + i * 300 + elapsed,
            elapsed_seconds=elapsed,
            events=events,
            active_agents_peak=active,
            cpu_seconds=cpu,
            io_source="linux_syscalls",
            read_count=reads,
            write_count=writes,
            read_bytes=read_bytes,
            write_bytes=write_bytes,
        )
        for i, (elapsed, events, active, cpu, reads, writes, read_bytes, write_bytes) in enumerate(measured)
    ]
    load = service_load.Snapshot(schema_version=1, generation="sample", process="100:123", windows=load_windows)
    monkeypatch.setattr(progress_service_load, "current_directory", lambda *_args: tmp_path)
    monkeypatch.setattr(service_load, "read_current", lambda *_args, **_kwargs: ("excessive", load))
    repo = ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    overrun_names = [f"20261201-010000-{index:03}.md" for index in range(1, 25)]
    unpushed_names = [f"20261201-020000-{index:03}.md" for index in range(1, 12)]
    old_names = [f"20261201-030000-{index:03}.md" for index in range(1, 9)]
    uwi_names = [f"20261201-040000-{index:03}.md" for index in range(1, 13)]
    new_wis = (
        NewWorkItem("20261201-050000-001.md", "implement", True, "inbox"),
        NewWorkItem("20261201-050000-002.md", "implement", True, "inbox"),
        *(NewWorkItem(f"20261201-060000-{index:03}.md", "process-loop", False) for index in range(1, 16)),
        *(NewWorkItem(name, "process-loop", False, answered_inbox=True) for name in uwi_names),
    )
    entries = (
        *((Path(name), repo.key, "", "processing", "awi") for name in overrun_names),
        *((Path(name), repo.key, "", "processing", "awi") for name in unpushed_names),
        *((Path(name), repo.key, "", "inbox", "awi") for name in old_names),
        *((Path(name), repo.key, "\n## 回答\n\n案Aを採用する。\n", "inbox", "uwi") for name in uwi_names),
    )
    assigned = progress_evidence.Assignments(complete=True)
    assigned.targets.add(repo.key)
    assigned.integrated_marks.update((repo.key, name) for name in old_names)
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args: assigned)
    overdue = tuple((name, 10000.0 + index * 60, 600.0, 3, False) for index, name in enumerate(overrun_names))
    monkeypatch.setattr(progress_findings, "time_overruns", lambda *_args, **_kwargs: (overdue, ("長い未確認理由" * 200,) * 42))
    monkeypatch.setattr(progress_evidence_lifecycle, "awaiting_push", lambda *_args: tuple(unpushed_names))
    scope = RepositorySnapshot(repo, entries, ReadinessResult(ready=tuple(old_names)), tmp_path)
    snapshot = ProgressWiSnapshot(new_wis, (scope,), (repo,))
    monkeypatch.setattr(listing, "progress_wi_snapshot", lambda *_args, **_kwargs: snapshot)

    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(tmp_path),
        "tool_name": "Read",
        "tool_input": {"file_path": str(tmp_path / "sample.txt")},
        "tool_response": {},
    }
    clock = {"now": 1801.0}
    monkeypatch.setattr(progress_self_check.time, "time", lambda: clock["now"])
    assert progress_self_check.claim_notice(payload, now=1.0) is None

    def delivered(when: float) -> str:
        clock["now"] = when
        result = _run_hook_in_process("posttooluse", payload)
        assert result.returncode == 0, result.stderr
        response = json.loads(result.stdout)
        return response["hookSpecificOutput"]["additionalContext"]

    first, second = (delivered(when) for when in (1801.0, 3601.0))
    assert "注意線を超えた: 6件" in first and first.count("代表: 区間") == 1
    assert "agents_serverの負荷" not in second
    assert "処理可能な新着WI: 計15件（例 20261201-060000-001.md" in first
    assert "処理可能な新着WI: 計15件。" in second
    assert "--category new_wi" not in second
    for body in (first, second):
        assert "未処理の是正 20件" in body and "長い是正の原文" not in body
        assert f"{contract}\n取り込み前のマージ用AWI" in body
        assert "回収可能な登録外worktree 10件" in body and "保持候補 10件" in body
        assert "長すぎる作業ツリー" not in body and "長すぎる保持理由" not in body
        assert "[unconfirmed] 未確認:" in body and "長い未確認理由" * 15 not in body
        assert "取り込み前のマージ用AWI 2件: 20261201-050000-001.md、20261201-050000-002.md" in body
        assert "20261201-060000-002.md" not in body
        assert "[answered_uwi] 回答済みで未着手のUWI: 12件（例 " in body
        assert "[overrun] 見込み超過: 24件（例 " in body
        assert "[unpushed] 統合済み・未反映: 11件（例 " in body
        assert "[old_integrated] 旧統合済み表示の要照合: 8件（例 " in body
        assert "WI処理量:" in body and "律速の観測:" in body and "点検時刻:" in body
        assert "atk run-script progress-check-detail" in body
        assert len(body) <= output_budget.NOTICE_BODY_CHARS
        combined = body + "\n" + "別の通常通知。" * 20
        response = {"hookSpecificOutput": {"additionalContext": combined}}
        assert not output_budget.bound_response(response, sid)
        assert notice_text.HOOK_OUTPUT_OVER_LIMIT_BODY not in response["hookSpecificOutput"]["additionalContext"]

    transcript = tmp_path / "progress.jsonl"
    transcript.write_text(
        json.dumps({"attachment": {"type": "hook_additional_context", "content": [first]}}) + "\n", encoding="utf-8"
    )
    (record,) = delivered_repost_gate.throughput_records(str(transcript))
    assert "adopted " in record["figures"] and "統合済み（観測待ち）" in record["figures"]
    assert "新規" in record["figures"] and "処理可能の残り" in record["figures"]
    assert "CPUの1分load" in record["bottlenecks"] and "見込み超過" in record["conditions"]

    before_state = session_state.read_state(sid)
    with pytest.raises(SystemExit) as exited:
        atk.main(["run-script", "progress-check-detail", "--", "--session-id", sid, "--json"], home=tmp_path)
    assert exited.value.code == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["pending_merge"]["count"] == 2
    assert detail["new_wi"]["count"] == 15
    assert detail["answered_uwi"]["count"] == 12
    assert detail["overrun"]["count"] == 24
    assert detail["unpushed"]["count"] == 11
    assert detail["old_integrated"]["count"] == 8
    assert session_state.read_state(sid) == before_state

    with pytest.raises(SystemExit) as filtered_exit:
        atk.main(
            ["run-script", "progress-check-detail", "--", "--session-id", sid, "--category", "overrun", "--json"],
            home=tmp_path,
        )
    assert filtered_exit.value.code == 0
    filtered = json.loads(capsys.readouterr().out)
    assert list(filtered.keys()) == ["overrun", "snapshot"]
    assert len(filtered["overrun"]["items"]) == 24

    with pytest.raises(SystemExit) as unknown_exit:
        atk.main(
            ["run-script", "progress-check-detail", "--", "--session-id", sid, "--category", "no_such_kind"],
            home=tmp_path,
        )
    assert unknown_exit.value.code == 2
    stderr = capsys.readouterr().err
    assert "未知の種類" in stderr and "overrun" in stderr and "new_wi" in stderr


@pytest.mark.parametrize("failure", ["baseline", "snapshot", "findings"])
@pytest.mark.parametrize("size", [1, 70])
def test_unconfirmed_progress_keeps_full_reason_in_detail(tmp_path, monkeypatch, capsys, failure, size):
    from agent_toolkit import atk  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import listing  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.formatters import NewWorkItem  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common.next_action import ActionableError  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks import output_budget  # pylint: disable=import-outside-toplevel

    sid = "baseline-diagnostic"
    path = tmp_path / "unreadable-work-contract.md"
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(progress_self_check.work_contract, "record_path", lambda _sid: path)
    reason = "登録の不一致: " + "、".join(f"github.com/example/target-{i}-maintenance" for i in range(size))
    next_action = "登録を読み直してください。"

    def fail(*_args, **_kwargs):
        raise ActionableError(reason, next_action=next_action)

    if failure == "baseline":
        snapshot = ProgressWiSnapshot(None, (), (), baseline_error=reason, unconfirmed={"new_wi": (reason,)})
    else:
        snapshot = ProgressWiSnapshot((NewWorkItem("20261203-000000-001.md", "process-loop", False),), (), ())
    monkeypatch.setattr(listing, "progress_wi_snapshot", fail if failure == "snapshot" else lambda *_a, **_kw: snapshot)
    if failure == "findings":
        monkeypatch.setattr(progress_self_check, "collect_progress_findings", fail)
        monkeypatch.setattr(progress_findings, "collect_progress_findings", fail)
    payload = {"session_id": sid, "cwd": str(tmp_path)}
    assert progress_self_check.claim_notice(payload, now=1.0) is None
    notice = progress_self_check.claim_notice(payload, now=1801.0)
    assert notice is not None and "未確認" in notice
    assert f"作業契約を読み直す: {path}\n" in notice
    if size == 1:
        assert reason in notice
        if failure != "baseline":
            assert next_action in notice
    else:
        assert reason not in notice
        assert f"progress-check-detail -- --session-id {sid}" in notice
    response = {"hookSpecificOutput": {"additionalContext": notice + "\n" + "別の通常通知。" * 20}}
    assert not output_budget.bound_response(response, sid)
    with pytest.raises(SystemExit, match="0" if failure == "baseline" else "2"):
        atk.main(["run-script", "progress-check-detail", "--", "--session-id", sid, "--json"], home=tmp_path)
    result = capsys.readouterr()
    if failure == "baseline":
        category = json.loads(result.out)["new_wi"]
        assert category["count"] is None and category["unconfirmed"] == [reason]
    else:
        assert reason in result.err and next_action in result.err
