"""progress_self_check.py の通常記録・観測・受領照合のテスト。  pyfltr: allow-comment"""

import json
import os
import time
import uuid
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import progress_evidence, progress_evidence_lifecycle, progress_findings
from agent_toolkit._atk.wi.formatters import NewWorkItem
from agent_toolkit._common import session_registry, session_state
from agent_toolkit._hooks import progress_self_check
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_INTERVAL = progress_self_check.SELF_CHECK_INTERVAL_SECONDS


def test_freeform_assignment_does_not_hide_progress_counts(tmp_path, monkeypatch):
    first, second, third = (f"20261201-110001-00{number}.md" for number in range(1, 4))
    launches = {
        "single": (None, f"## 目的\n{first}"),
        "multiple": (None, f"## 目的\n{second} と {third} と {second}"),
        "unnamed": (None, "## 目的\n助言する"),
        "malformed": ("exec.subagent.md", "起動\n入力:\n## 目的"),
        "review": ("reader-fit-review.subagent.md", "起動\n入力:\n対象: 画面\n"),
    }

    def resolve(session):
        role, prompt = launches[session]
        return SimpleNamespace(
            owner_root_session_id="owner",
            state=session_registry.Resolution.RUNNING,
            resume_pending=False,
            live_executors=[SimpleNamespace(pid=123)],
            resume_info=SimpleNamespace(
                cwd=str(tmp_path), launch_info=session_registry.LaunchInfo(task_role=role, prompt=prompt)
            ),
        )

    common = tmp_path / ".git"
    result = progress_evidence.Assignments(complete=True)
    scan = progress_evidence._AssignmentScan(
        result, "owner", dict.fromkeys(launches), {}, 0.0, lambda *_: None, target_keys=((common, "repo"),)
    )
    monkeypatch.setattr(session_registry, "resolve", resolve)
    monkeypatch.setattr(progress_evidence_lifecycle, "publication_common", lambda _path: common)
    for session in launches:
        progress_evidence._assigned_session(scan, session, {"owner_agent_id": "main"}, tmp_path)
    assert result.complete
    assert result.unassigned_sessions == 2
    assert {name for name in (first, second, third) if result.for_wi("repo", name)} == {first, second, third}
    assert not (result.targets or result.receipts or result.selection or result.lane_pending)


def _seed(session_id: str, agent_id: str, *, started_at: float, last_notified_at: float) -> None:
    def _mutate(state: dict) -> dict:
        entries = dict(state.get(progress_self_check.STATE_KEY, {}))
        entries[agent_id] = {"started_at": started_at, "last_notified_at": last_notified_at}
        state[progress_self_check.STATE_KEY] = entries
        return state

    assert session_state.update_state(session_id, _mutate)


def _session_id() -> str:
    return f"self-check-{uuid.uuid4().hex}"


def _due_notice(sid: str, *, agent: str | None = None) -> str:
    now = time.time()
    payload = {"session_id": sid, **({"agent_id": agent} if agent else {})}
    _seed(sid, agent or "main", started_at=now - 2 * _INTERVAL, last_notified_at=now - _INTERVAL - 1)
    generated = progress_self_check.claim_notice(payload, now=now)
    assert generated is not None
    return generated


def _in_process(subcommand: str, payload: dict) -> str:
    result = _run_hook_in_process(subcommand, payload)
    assert result.returncode == 0, result.stderr
    if not result.stdout:
        return ""
    return json.loads(result.stdout)["hookSpecificOutput"].get("additionalContext", "")


def test_process_loop_point_lists_merge_candidate(monkeypatch):
    from agent_toolkit._atk.wi import listing  # pylint: disable=import-outside-toplevel

    sid = _session_id()
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    name = "20261123-145959-001.md"
    monkeypatch.setattr(
        listing,
        "progress_wi_snapshot",
        lambda _sid, **_kwargs: listing.ProgressWiSnapshot((NewWorkItem(name, "implement", True),), (), ()),
    )

    payload = {"session_id": sid}
    assert progress_self_check.claim_notice(payload, now=1.0) is None
    assert progress_self_check.claim_notice(payload, now=1800.0) is None
    notice = progress_self_check.claim_notice(payload, now=1801.0)
    assert notice and f"取り込み前のマージ用AWI 1件: {name}" in notice
    assert "最初に取り込む" in notice and "一時停止の対象外" in notice


def test_process_loop_point_shows_local_candidates_without_initial_scope(tmp_path, monkeypatch):
    from agent_toolkit._atk import config  # pylint: disable=import-outside-toplevel
    from agent_toolkit.atk_test import _setup_notes, _write_awi_file  # pylint: disable=import-outside-toplevel

    sid = _session_id()
    notes = _setup_notes(tmp_path)
    from agent_toolkit._testing import git_repository  # pylint: disable=import-outside-toplevel

    git_repository.init_repository(notes, commit_message="隔離したWIキュー")
    _write_awi_file(notes, "20261123-140000-001.md", source="implement")
    git_repository.commit_all(notes, "WIを確定")
    repo = config.ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repo,))
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)

    notification = _due_notice(sid)
    assert "新着WIは未確認（開始時集合なし）" in notification
    assert notification.count("github.com/example/foo: 対象の稼働担当未確認（処理可能1件）") == 1
    assert "担当不在" not in notification


def test_progress_uses_prepared_registration_and_branch_settings_without_reloading(tmp_path, monkeypatch):
    from agent_toolkit._atk import config, config_repositories  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import listing  # pylint: disable=import-outside-toplevel
    from agent_toolkit.atk_test import _setup_notes, _write_awi_file  # pylint: disable=import-outside-toplevel

    sid = _session_id()
    notes = _setup_notes(tmp_path)
    from agent_toolkit._testing import git_repository  # pylint: disable=import-outside-toplevel

    git_repository.init_repository(notes, commit_message="隔離したWIキュー")
    name = "20261123-140000-001.md"
    _write_awi_file(notes, name, source="implement")
    git_repository.commit_all(notes, "WIを確定")
    repo_id = "github.com/example/foo"
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    registered = tuple(
        config.ConfiguredRepository(repo_id, tmp_path, tmp_path / ".git", branch, "develop") for branch in ("develop", "master")
    )
    registered_branches = {repo_id: config_repositories.BranchSettings(("develop", "master"), "develop", {})}

    def unexpected():
        pytest.fail("取得済みの設定を読み直した")

    monkeypatch.setattr(config, "resolve_configured_repositories", unexpected)
    monkeypatch.setattr(config, "repository_branch_settings", unexpected)
    progress = listing.progress_wi_snapshot(
        sid, include_current=True, registered=registered, branch_settings=registered_branches
    )
    assert progress is not None and progress.new_wis is None
    assert progress.registered == registered
    assert [tuple(row.readiness.ready) for row in progress.repositories] == [(name,), ()]


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(2.0, reason="実キュー・2階層の受領と交代・別の公開worktreeを通常PostToolUseで照合する（CPU実測1.84秒）")
def test_posttooluse_reads_observation_start_and_assignment_from_normal_records(tmp_path, monkeypatch):
    from agent_toolkit import atk  # pylint: disable=import-outside-toplevel
    from agent_toolkit._agents_server import agents_wait, shared_layout, wait_run  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk import config, lane_records, managed_temp  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import listing  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common import session_registry  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common.process_identity import ProcessIdentity  # pylint: disable=import-outside-toplevel
    from agent_toolkit._testing import git_repository  # pylint: disable=import-outside-toplevel
    from agent_toolkit._testing.wi_mutations_support import _disable_transition_git  # pylint: disable=import-outside-toplevel
    from agent_toolkit.atk_test import _setup_notes, _write_awi_file  # pylint: disable=import-outside-toplevel

    sid = _session_id()
    worker = sid + "-worker"
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main", commit_message="隔離したWIキュー")
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    managed = managed_temp.resolve_session_temp(sid)
    repo = git_repository.init_repository(tmp_path / "code", initial_branch="main", commit_message="初期状態")
    head = git_repository.git_output(repo, "rev-parse", "HEAD")
    orphan = managed / "process-wi-unregistered"
    scopes = (
        config.ConfiguredRepository("github.com/example/foo", repo, repo / ".git"),
        *(
            config.ConfiguredRepository(f"github.com/example/{target}", repo, tmp_path / target)
            for target in ("gv", "lc", "pytilpack", "blocked")
        ),
    )
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: scopes)
    observation = "20261123-140000-001.md"
    selection_only = "20261122-140000-001.md"
    deferred = "20261122-140000-002.md"
    waiting = "20261121-120000-001.md"
    old_mark = "20261122-140000-003.md"
    nested_waiting = "20261126-120000-001.md"
    for wi in (observation, selection_only, deferred, old_mark):
        path = _write_awi_file(notes, wi, source="implement")
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")
    _write_awi_file(notes, waiting, source="implement")
    for index, scope in enumerate(scopes[1:], 1):
        _write_awi_file(notes, f"20261126-120000-{index:03}.md", target_repo=scope.repo_id, source="implement")
    _write_awi_file(notes, "20261126-120000-005.md", target_repo="github.com/example/unregistered", source="implement")

    elapsed = time.time() - 2 * _INTERVAL
    import datetime  # pylint: disable=import-outside-toplevel

    from agent_toolkit._atk.wi import snapshot  # pylint: disable=import-outside-toplevel

    future = datetime.datetime.fromtimestamp(time.time() + 3 * _INTERVAL, datetime.UTC).isoformat()
    with monkeypatch.context() as mutation:
        _disable_transition_git(mutation)
        with pytest.raises(SystemExit) as cooled:
            atk.main(["wi", "edit", "20261126-120000-004.md", "--cooldown-until", future], home=tmp_path)
    assert cooled.value.code == 0

    with monkeypatch.context() as clock:
        clock.setattr(snapshot.time, "time", lambda: elapsed)
        with pytest.raises(SystemExit) as listed:
            atk.main(["wi", "list", "--skip-pull", "--configured-repos", "--state", "processable"], home=tmp_path)
    assert listed.value.code == 0

    details = managed / "observation.md"
    evidence = {
        "対象": scopes[0].key,
        "公開HEAD": head,
        "環境": "隔離環境",
        "反映確認時刻": datetime.datetime.fromtimestamp(elapsed, datetime.UTC).isoformat(),
        "結果": "隔離した配備先で対象版の起動と応答を確認",
    }

    def observation_record(wi, *, earliest=None, mode="needs-verify", scope=scopes[0]):
        observed = {**evidence, "対象": scope.key}
        details.write_text(
            f"- 実装commit: {head}\n- 観測できる最も早い時刻: {earliest or evidence['反映確認時刻']}\n"
            f"- 観測環境: 隔離環境\n- 観測先への反映: {json.dumps(observed, ensure_ascii=False)}\n- 観測待機: なし\n",
            encoding="utf-8",
        )
        with monkeypatch.context() as mutation:
            _disable_transition_git(mutation)
            with pytest.raises(SystemExit) as saved:
                atk.main(["wi", "record-observation", wi, mode, "--body-file", str(details)], home=tmp_path)
        assert saved.value.code == 0
        git_repository.commit_all(notes, "観測記録を確定")

    observation_record(observation)

    def lane_inputs(owner, scope, rows, *, lane="lane-01", lane_session=None):
        lane_session = lane_session or owner
        directory = lane_records.session_directory(lane_session)
        directory.mkdir(parents=True, exist_ok=True)
        record = directory / f"{lane}.json"
        owner_temp = managed_temp.resolve_session_temp(owner)
        selection = owner_temp / f"selection-{lane}.yaml"
        handoff = owner_temp / f"handoff-{lane}.md"
        selection.write_text(json.dumps({"選定": rows}, ensure_ascii=False), encoding="utf-8")
        record.write_text(
            json.dumps(
                {
                    "session_id": lane_session,
                    "lane": lane,
                    "base_branch": "main",
                    "branch": f"test-{lane_session}-{lane}",
                    "worktree": str(repo),
                    "selection_file": str(selection),
                    "common_dir": str(scope.common_dir),
                    "selection": {"lane_wis": [row["WI"] for row in rows], "processed_wis": []},
                }
            ),
            encoding="utf-8",
        )
        launch = session_registry.LaunchInfo(
            task_role="exec.subagent.md",
            prompt=(
                f"起動\n入力:\n担当種別: レーン担当\nレーン識別子: {lane}\n所有登録: {record}\n"
                f"選定結果の出力先ファイル: {selection}\n統合先branch: main\n引き継ぎ記録先: {handoff}\n"
            ),
        )
        return selection, handoff, launch

    rows = [
        {"レーン": "lane-01", "WI": waiting},
        {"レーン": "lane-01", "WI": old_mark, "統合状態": "統合済み"},
        {"レーン": "lane-01", "WI": selection_only, "再開位置": "反映後の観測だけが残る（計画なし）"},
    ]
    selection, handoff, launch = lane_inputs(sid, scopes[0], rows)

    def log_start(file, step, wi):
        with pytest.raises(SystemExit) as logged:
            atk.main(
                ["run-script", "plan-progress", "--", str(file), "--handoff", "--completed-step", step, "--result", wi],
                home=tmp_path,
            )
        assert logged.value.code == 0

    process = ProcessIdentity.of(os.getpid())
    assert process is not None
    session_registry.publish(
        worker,
        state=session_registry.PublicationState.PENDING_RUNNING,
        processes=(process, process),
        cwd=str(repo),
        owner_root_session_id=sid,
        launch_info=launch,
    )
    status = shared_layout.status_directory(sid)
    wait_directory = status / "wait-results" / "root.json"
    wait_directory.mkdir(parents=True)
    projection = status / "root.json"
    projection.write_text(
        json.dumps(
            {
                "version": 1,
                "host_session_id": sid,
                "heartbeat_at": datetime.datetime.now(datetime.UTC).isoformat(),
                "writer_process": process.payload(),
                "sessions": [{"session_id": worker, "status": "running"}],
            }
        ),
        encoding="utf-8",
    )
    payload = {"session_id": sid, "cwd": str(repo), "hook_event_name": "PostToolUse"}
    _in_process(
        "posttooluse",
        {
            **payload,
            "tool_name": "mcp__agents_server__start",
            "tool_input": {"cwd": str(repo), "subagent_md_path": "/roles/exec.subagent.md"},
            "tool_response": {"session_id": worker, "root_session_id": sid, "status": "running", "cwd": str(repo)},
        },
    )

    def deliver(session, response, *, owner=sid):
        token = uuid.uuid4().hex
        directory = wait_directory if owner == sid else status / "wait-results" / f"{owner}.json"
        directory.mkdir(parents=True, exist_ok=True)
        output = directory / f"{token}.json"
        body = f'<atk-auto source="agents-notify" kind="delivery" from="delegate:{session}">\n{response}\n</atk-auto>'
        result = wait_run.RunningRun(run_id=token, targets=[session]).publish(
            json.dumps({"session_id": session, "status": "running", "notices": [{"body": body}]}),
            0,
            "stdout",
        )
        output.write_text(result.model_dump_json(), encoding="utf-8")
        assert agents_wait._consume_wait_result(output, recipient_session_id=owner) == 0  # pylint: disable=protected-access
        receipts = session_state.read_state(owner)["agents_server_sessions"][session]["progress_receipt"]
        assert str(output) in {path for kind in receipts.values() for path in kind.values()}

    acquired = 0
    take_snapshot = listing.configured_repo_snapshot

    def counted(*args, **kwargs):
        nonlocal acquired
        if kwargs.get("entries") is not None:
            acquired += 1
        return take_snapshot(*args, **kwargs)

    monkeypatch.setattr(listing, "configured_repo_snapshot", counted)

    def tick(*, offset=0):
        if git_repository.git_output(notes, "status", "--porcelain"):
            git_repository.commit_all(notes, "WIの変更を確定")
        before = acquired
        now = time.time() + offset
        _seed(sid, "main", started_at=now - 2 * _INTERVAL, last_notified_at=now - _INTERVAL - 1)
        with monkeypatch.context() as clock:
            from types import SimpleNamespace  # pylint: disable=import-outside-toplevel

            clock.setattr(progress_self_check, "time", SimpleNamespace(time=lambda: now))
            notice = _in_process("posttooluse", {**payload, "tool_name": "Read", "tool_input": {}})
        assert acquired == before + 1
        return notice

    def detail_lines(offset=0, category=None):
        now = time.time() + offset
        progress = listing.progress_wi_snapshot(sid, include_current=True)
        assert progress is not None
        categories, *_ = progress_self_check.collect_progress_findings(sid, progress, now, session_state.read_state(sid))
        if category is None:
            return [item for row in categories.values() for item in row.items]
        selected = categories.get(category)
        return list(selected.items) if selected is not None else []

    first = tick()
    assert "未確認:" in first
    assert "github.com/example/unregistered" not in first
    assert f"旧統合済み表示の要照合: 1件（例 {scopes[0].key} {old_mark}（現在の担当・成果を未確認）" in first
    first_unconfirmed = detail_lines(category="unconfirmed")
    assert any("対象の稼働担当未確認" in line for line in first_unconfirmed)
    assert any(f"着手・再開の根拠未確認1件（例 {waiting}）" in line for line in first_unconfirmed)
    assert any("反映後観測の根拠未確認" in line for line in first_unconfirmed)
    log_start(handoff, "着手待ち", waiting)
    deliver(worker, f"受領WI: {selection_only}")
    deliver(worker, f"計画検査完了\n計画ファイル: {managed / 'plan.md'}\n統合区分: マージあり\nAWI: {waiting}")
    assert f"{old_mark}（処理可能・担当なし" in tick()
    observation_record(old_mark, mode="reimplement")
    boundary = int(time.time())
    monkeypatch.setattr(progress_findings, "current_restart", lambda _notes, _path, _body, at, _revision: at >= boundary)
    assert f"{old_mark}（再実装が残る" in tick()
    deliver(worker, f"受領WI: {old_mark}")
    log_start(handoff, "実再開", old_mark)
    assert f"{old_mark}（実再開を確認）" in tick(offset=1)
    git_repository.run_git(repo, "worktree", "add", "--detach", str(orphan), head)
    notice = tick(offset=_INTERVAL + 60)
    assert f"反映後観測の担当なし: 1件（例 {scopes[0].key} {observation}）" in notice
    assert f"着手・再開待ち: 1件（例 {scopes[0].key} {waiting}（着手可能から31分）" in notice
    assert "対象担当なし: 3件（例 " in notice
    unassigned_targets = detail_lines(offset=_INTERVAL + 60, category="unassigned_target")
    for scope in scopes[1:4]:
        assert any(f"{scope.key}（処理可能1件" in line for line in unassigned_targets)
    assert scopes[4].key not in notice
    assert "回収可能な登録外worktree 1件。" in notice and str(orphan) not in notice
    git_repository.run_git(repo, "worktree", "remove", str(orphan))

    observation_record(observation, earliest=future)
    assert "反映後観測の担当なし:" not in tick()
    observation_record(selection_only, mode="reimplement")
    assert all("反映後観測の根拠未確認" not in line for line in detail_lines(category="unconfirmed"))
    observation_record(observation)
    assert f"反映後観測の担当なし: 1件（例 {scopes[0].key} {observation}）" in tick()

    nested_id = sid + "-direct-lane"
    nested_selection, nested_handoff, nested_launch = lane_inputs(
        sid, scopes[1], [{"レーン": "lane-02", "WI": nested_waiting}], lane="lane-02", lane_session=f"{sid}-scope1"
    )
    session_registry.publish(
        nested_id,
        state=session_registry.PublicationState.PENDING_RUNNING,
        processes=(process, process),
        cwd=str(repo),
        owner_root_session_id=sid,
        launch_info=nested_launch,
    )
    updated = json.loads(projection.read_text(encoding="utf-8"))
    updated["sessions"].append({"session_id": nested_id, "status": "running"})
    projection.write_text(json.dumps(updated), encoding="utf-8")
    _in_process(
        "posttooluse",
        {
            **payload,
            "tool_name": "mcp__agents_server__start",
            "tool_input": {"cwd": str(repo), "subagent_md_path": "/roles/exec.subagent.md"},
            "tool_response": {"session_id": nested_id, "root_session_id": sid, "status": "running", "cwd": str(repo)},
        },
    )
    deliver(nested_id, f"受領WI: {nested_waiting}")
    assigned_notice = tick()
    assert "未確認:" in assigned_notice
    assert any(f"{scopes[1].key}: 着手・再開の根拠未確認1件" in line for line in detail_lines(category="unconfirmed"))
    assert "対象担当なし: 2件（例 " in assigned_notice
    assert any(f"{scopes[3].key}（処理可能1件" in line for line in detail_lines(category="unassigned_target"))

    log_start(nested_handoff, "実着手", nested_waiting)
    assert all(f"{scopes[1].key}: 着手・再開" not in line for line in detail_lines())
    log_start(nested_handoff, "着手待ち", nested_waiting)
    assert "着手・再開待ち:" not in tick()
    assert f"着手・再開待ち: 2件（例 {scopes[0].key} {waiting}" in tick(offset=_INTERVAL + 60)
    assert any(
        f"{scopes[1].key} {nested_waiting}（着手可能から" in line
        for line in detail_lines(offset=_INTERVAL + 60, category="late_start")
    )
    log_start(nested_handoff, "実再開", nested_waiting)
    log_start(handoff, "実再開", waiting)
    assert "着手・再開待ち" not in tick(offset=_INTERVAL + 60)

    rows.append({"レーン": "lane-01", "WI": observation})
    selection.write_text(json.dumps({"選定": rows}, ensure_ascii=False), encoding="utf-8")
    deliver(worker, f"受領WI: {observation}")
    deliver(worker, f"計画検査完了\n計画ファイル: {managed / 'plan.md'}\n統合区分: マージあり\nAWI: {waiting}")
    observation_received = tick()
    assert "反映後観測の" not in observation_received
    assert "対象担当なし: 2件（例 " in observation_received
    assert any(f"{scopes[3].key}（処理可能1件" in line for line in detail_lines(category="unassigned_target"))

    def publish_closed(session, launch_info, *, cwd=repo):
        session_registry.publish(
            session,
            state=session_registry.PublicationState.RESULT_COMPLETED,
            cwd=str(cwd),
            owner_root_session_id=sid,
            launch_info=launch_info,
        )

    publish_closed(worker, launch)
    updated["sessions"] = [row for row in updated["sessions"] if row["session_id"] != worker]
    projection.write_text(json.dumps(updated), encoding="utf-8")
    assert f"反映後観測の担当なし: 1件（例 {scopes[0].key} {observation}）" in tick()

    nested_observation = "20261126-140000-001.md"
    nested_path = _write_awi_file(notes, nested_observation, source="implement", target_repo=scopes[1].repo_id)
    nested_path.write_text(
        nested_path.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8"
    )
    observation_record(nested_observation, scope=scopes[1])
    decision = json.loads(nested_selection.read_text(encoding="utf-8"))
    decision["選定"].append({"レーン": "lane-02", "WI": nested_observation})
    nested_selection.write_text(json.dumps(decision, ensure_ascii=False), encoding="utf-8")
    deliver(nested_id, f"受領WI: {nested_observation}")
    nested_alert = f"{scopes[1].key} {nested_observation}"
    successor = nested_id + "-next"
    transfer = json.dumps(
        {"対象": scopes[1].key, "WI": nested_observation, "旧担当": nested_id, "新担当": successor},
        ensure_ascii=False,
    )
    (managed / "work-contract.md").write_text(f"## 完遂事項\n\n- 移管: {transfer}\n", encoding="utf-8")
    before_transfer = tick()
    assert nested_alert not in detail_lines(category="observation_owner")
    assert "移管の要照合: 1件（例 " in before_transfer
    assert "統括が決めた移管（未実行）" in before_transfer
    publish_closed(nested_id, nested_launch)
    updated["sessions"] = [row for row in updated["sessions"] if row["session_id"] != nested_id]
    projection.write_text(json.dumps(updated), encoding="utf-8")
    assert nested_alert in detail_lines(category="observation_owner")
    observation_record(nested_observation, scope=scopes[1], earliest=future)
    assert nested_alert not in detail_lines(category="observation_owner")
    observation_record(nested_observation, scope=scopes[1])
    session_registry.publish(
        successor,
        state=session_registry.PublicationState.PENDING_RUNNING,
        processes=(process, process),
        cwd=str(repo),
        owner_root_session_id=sid,
        launch_info=nested_launch,
    )
    updated["sessions"].append({"session_id": successor, "status": "running"})
    projection.write_text(json.dumps(updated), encoding="utf-8")
    _in_process(
        "posttooluse",
        {
            **payload,
            "tool_name": "mcp__agents_server__start",
            "tool_input": {"cwd": str(repo), "subagent_md_path": "/roles/exec.subagent.md"},
            "tool_response": {"session_id": successor, "root_session_id": sid, "status": "running", "cwd": str(repo)},
        },
    )
    pending_transfer = tick()
    assert "未確認:" in pending_transfer
    assert any(f"{scopes[1].key}: 反映後観測の根拠未確認1件" in line for line in detail_lines(category="unconfirmed"))
    assert "統括が決めた移管（起動受付のみ・実受領未確認）" in pending_transfer
    deliver(successor, f"受領WI: {nested_observation}\n受領WI: {nested_waiting}")
    transferred = tick()
    assert all(f"{scopes[1].key}: 反映後観測の根拠未確認" not in line for line in detail_lines(category="unconfirmed"))
    assert f"{nested_observation}: 統括が決めた移管" not in transferred

    publication_role = "/roles/publication.subagent.md"
    publication_checkout = tmp_path / "publisher-worktree"
    git_repository.run_git(repo, "worktree", "add", "--detach", str(publication_checkout), head)
    git_repository.run_git(repo, "worktree", "lock", str(publication_checkout))

    def finish_publication(publisher, target):
        _in_process(
            "posttooluse",
            {
                **payload,
                "tool_name": "mcp__agents_server__start",
                "tool_input": {"cwd": str(publication_checkout), "subagent_md_path": publication_role},
                "tool_response": {
                    "session_id": publisher,
                    "root_session_id": sid,
                    "status": "running",
                    "cwd": str(publication_checkout),
                },
            },
        )
        deferred_input = json.dumps([{"awi": deferred, "commit": head}])
        pending = json.dumps({"対象": target, "AWI": [deferred]}, ensure_ascii=False)
        final = (
            f"公開完了\n実行した公開工程: 隔離環境での確認\n- 反映後の観測だけが残るAWI: {pending}\n延期後にadoptしたAWI: []"
        )
        publish_closed(
            publisher,
            session_registry.LaunchInfo(
                task_role="publication.subagent.md",
                prompt=f"起動\n入力:\n延期adopt: {deferred_input}\n",
                final_responses=((0, final),),
            ),
            cwd=publication_checkout,
        )

    finish_publication(sid + "-different-branch", f"{scopes[0].key}@different")
    assert all(f"{scopes[0].key}: 反映後観測の根拠未確認" not in line for line in detail_lines(category="unconfirmed"))
    finish_publication(sid + "-publish", scopes[0].key)
    assert any(f"{scopes[0].key}: 反映後観測の根拠未確認1件" in line for line in detail_lines(category="unconfirmed"))
    git_repository.run_git(repo, "worktree", "unlock", str(publication_checkout))
    git_repository.run_git(repo, "worktree", "remove", str(publication_checkout))


def test_progress_receipt_uses_formal_plan_fields_not_quoted_or_comment_lines():
    from agent_toolkit._agents_server.wait_delivery import assignment_wis  # pylint: disable=import-outside-toplevel

    first = "20261129-003252-001.md"
    second = "20261129-003433-001.md"
    third = "20261129-004455-001.md"
    unrelated = "20261129-004455-002.md"
    body = (
        f"計画検査完了  \r\n計画ファイル: /plan-1.md  \r\n統合区分: マージあり  \r\nAWI: {first}\r\n"
        f"\r\n計画ファイル: /plan-2.md\r\n統合区分: マージなし\r\nAWI: `{second}`,`{third}`\r\n"
        f"\r\n```text\r\n計画ファイル: /example.md\r\n統合区分: マージあり\r\nAWI: {unrelated}\r\n```"
    )
    assert assignment_wis(body) == {first, second, third}
    assert not assignment_wis(f"```\n受領WI: {first}\n```")
    assert not assignment_wis(f"結果: 引き継ぎ例\n担当なし: {first}")
