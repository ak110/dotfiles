# pylint: disable=protected-access

import datetime
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import progress_evidence, progress_evidence_lifecycle, progress_findings
from agent_toolkit._atk.config_settings import ConfiguredRepository
from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, RepositorySnapshot
from agent_toolkit._atk.wi.readiness import ReadinessResult
from agent_toolkit._common.session_registry import LaunchInfo, ResumeInfo
from agent_toolkit._hooks import progress_self_check
from agent_toolkit._plan import locations, owner_records
from agent_toolkit._testing import git_repository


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


def test_progress_detail_script_returns_all_categories(tmp_path, monkeypatch, capsys):
    from agent_toolkit import atk  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import listing  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.formatters import NewWorkItem  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common import session_state  # pylint: disable=import-outside-toplevel

    sid = str(uuid.uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    assert session_state.update_state(sid, session_state.set_process_wi_invoked)
    for key in ("AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_DELEGATED_SESSION"):
        monkeypatch.delenv(key, raising=False)
    repo = ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    overrun_names = [f"20261201-010000-{index:03}.md" for index in range(1, 25)]
    unpushed_names = [f"20261201-020000-{index:03}.md" for index in range(1, 12)]
    old_names = [f"20261201-030000-{index:03}.md" for index in range(1, 9)]
    uwi_names = [f"20261201-040000-{index:03}.md" for index in range(1, 13)]
    new_wis = (
        NewWorkItem("20261201-050000-001.md", "implement", True, "inbox"),
        NewWorkItem("20261201-050000-002.md", "implement", True, "inbox"),
        # implementが既存AWIから作ったマージ用AWIは、sourceによらずmerge_branchで取り込み待ちに数える。 pyfltr: allow-comment
        NewWorkItem("20261201-050000-003.md", "process-wi", True),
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

    before_state = session_state.read_state(sid)
    with pytest.raises(SystemExit) as exited:
        atk.main(["run-script", "progress-check-detail", "--", "--session-id", sid, "--json"], home=tmp_path)
    assert exited.value.code == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["pending_merge"]["count"] == 3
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
