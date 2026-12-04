# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
"""待機CLIの終了結果と配送案内を検証する。"""

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    delegation_ownership,
    result_projection,
    shared_layout,
    shared_roots,
    state,
    wait_output,
)
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import progress_service_load, service_load, session_registry, task_documents
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing.agents_wait_support import _running_body, _wait_for_session_1_result, _write_own_status
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules
from agent_toolkit._testing.output_policy_support import assert_output_policy


@pytest.mark.parametrize("agent", [False, True], ids=["human", "agent"])
@pytest.mark.parametrize("status", ["completed", "failed"])
def test_cli_wait_reports_waiting_state_to_human_terminal(monkeypatch, wait_environment, capsys, agent, status):
    _write_own_status(wait_environment, [{"session_id": "session-1"}])
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 30)
    monkeypatch.setattr(agents_wait, "is_human_terminal", lambda: not agent)
    observed = []

    def release_result(_seconds):
        observed.append(capsys.readouterr())
        wait_environment.mkdir(parents=True, exist_ok=True)
        (wait_environment / "session-1.json").write_text(json.dumps({"status": status}), encoding="utf-8")

    monkeypatch.setattr(agents_wait.time, "sleep", release_result)
    assert _wait_for_session_1_result(wait_environment) == 0
    assert observed and not observed[0].out
    if agent:
        assert not observed[0].err
    else:
        assert "待機中" in observed[0].err and "session-1" in observed[0].err
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == status and result["session_id"] == "session-1"
    if status == "failed":
        assert result["next_action"]


def test_agents_wait_outputs_every_retained_result(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """未回収の終了時の結果を識別子順のJSON Linesで全件返し、回収した結果ファイルを残さない。

    作業の失敗で終了した結果には、同じsessionへの継続か巻き取りの次の操作が付く。
    欠けると委譲元は失敗の結果だけを受け取り、同じ候補での再起動を繰り返し得る。
    """
    wait_environment.mkdir(parents=True)
    first = {"session_id": "session-1", "status": "completed", "turn_seq": 2}
    second = {"session_id": "session-2", "status": "failed"}
    (wait_environment / "session-1.json").write_text(json.dumps(first), encoding="utf-8")
    (wait_environment / "session-2.json").write_text(json.dumps(second), encoding="utf-8")

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    captured = capsys.readouterr()
    completed, failed = [json.loads(line) for line in captured.out.splitlines()]
    assert completed == {"session_id": "session-1", "status": "completed"}
    assert "turn_seq" not in completed
    next_action = failed.pop("next_action")
    assert failed == second
    assert "`send_message`" in next_action
    assert "作業を巻き取る" in next_action
    assert "handoff_from" not in next_action
    assert not captured.err
    assert not (wait_environment / "session-1.json").exists()
    assert not (wait_environment / "session-2.json").exists()


def test_agy_shell_waits_for_child_and_notifies_its_parent(
    wait_environment: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = "root-session"
    shell = {
        "AGENT_TOOLKIT_OWNER_SESSION": root,
        "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
        "AGENT_TOOLKIT_STATUS_HOST_SESSION": "writer",
        "ANTIGRAVITY_CONVERSATION_ID": "agy-conv",
        "AI_AGENT": "1",
    }
    shared_roots.write_host_alias(root, "writer", "agy-conv", tmp_path)
    _write_own_status(wait_environment, [{"session_id": "agy-conv"}])
    wait_environment.mkdir()
    (wait_environment / "grandchild.json").write_text(
        json.dumps({"session_id": "grandchild", "status": "completed", "owner_status_file": "writer.json"}), encoding="utf-8"
    )
    with monkeypatch.context() as child_environment:
        child_environment.delenv("CLAUDE_CODE_SESSION_ID")
        for key, value in shell.items():
            child_environment.setenv(key, value)
        with pytest.raises(SystemExit, match="^0$"):
            atk.main(["agents", "wait"])
        assert "終了行: session_id=grandchild label=なし status=completed" in capsys.readouterr().out
        with pytest.raises(SystemExit, match="^0$"):
            atk.main(["agents", "notify", "--body", "委譲先から親への連絡"])
        (notice,) = shared_layout.notices_directory(root, tmp_path).glob("agy-conv.*.json")
        capsys.readouterr()
    (wait_environment / "agy-conv.json").write_text(
        json.dumps({"session_id": "agy-conv", "status": "completed", "owner_status_file": "root.json"}), encoding="utf-8"
    )
    with pytest.raises(SystemExit, match="^0$"):
        atk.main(["agents", "wait"])
    output = json.loads(capsys.readouterr().out)
    assert output["session_id"] == "agy-conv"
    assert "委譲先から親への連絡" in output["notices"][0]["body"]
    assert not notice.exists()


@pytest.mark.parametrize("turn_seq", [1, 2, 4], ids=["initial-turn", "followup-turn", "auto-resumed-turn"])
@pytest.mark.parametrize(
    ("engine", "error", "handoff"),
    [
        ("codex", {"codexErrorInfo": "usageLimitExceeded"}, True),
        ("codex", {"codexErrorInfo": "serverOverloaded"}, True),
        ("codex", {"codexErrorInfo": "rateLimitExceeded"}, True),
        ("claude", {"apiErrorStatus": 429}, True),
        ("claude", {"apiErrorStatus": 401}, True),
        ("claude", {"apiErrorStatus": 403}, True),
        ("claude", {"apiErrorStatus": 529}, True),
        ("claude", {"apiErrorStatus": 429, "usageLimit": {"type": "five_hour"}}, False),
        ("agy", {"stderr": "capacity exhausted"}, True),
        ("codex", {"message": "作業の検証失敗"}, False),
    ],
)
def test_agents_wait_handoff_guidance_matches_backend_availability(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    engine: str,
    error: dict[str, object],
    handoff: bool,
    turn_seq: int,
) -> None:
    """全turnの可用性失敗で前任ID付きstartを案内し、作業失敗と解除待ちは継続・巻き取りを保つ。"""
    wait_environment.mkdir(parents=True)
    payload = {"status": "failed", "agent_message": "進捗全文", "engine": engine, "error": error, "turn_seq": turn_seq}
    (wait_environment / "predecessor.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])
    result = json.loads(capsys.readouterr().out)
    action = result["next_action"]
    if handoff:
        assert '{"handoff_from": "predecessor"}' in action
        assert "send_message" not in action
    else:
        assert "send_message" in action
        assert "handoff_from" not in action
    assert result["agent_message"] == "進捗全文"


def test_wait_result_preserves_started_model() -> None:
    session = state.SessionState(
        "session-1", "/workspace", engine="claude", model="opus", effort="high", model_type="claude:opus/high"
    )
    session.status = "completed"
    session.agent_message = "完了"
    payload = state.terminal_result_payload(session)
    assert wait_output.public_wait_response(payload) == {  # pylint: disable=protected-access
        "status": "completed",
        "agent_message": "完了",
        "engine": "claude",
        "model": "opus",
        "effort": "high",
        "model_type": "claude:opus/high",
    }


def test_agents_wait_rows_carry_launch_label_and_body_file(
    monkeypatch: pytest.MonkeyPatch,
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wait_environment.mkdir(parents=True)
    message = '## 結果\n\n- `a`と"b"を確認した\n'
    (wait_environment / "session-1.json").write_text(
        json.dumps({"status": "completed", "agent_message": message, "turn_seq": 3, "session": {"label": "依頼A"}}),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])
    terminal = json.loads(capsys.readouterr().out)
    assert terminal["label"] == "依頼A"
    body_path = pathlib.Path(terminal["agent_message_path"])
    assert body_path.name == "session-1.md"
    assert body_path.read_text(encoding="utf-8") == message == terminal["agent_message"]

    _write_own_status(wait_environment, [{"session_id": "session-2", "status": "running", "label": "依頼B"}])
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0.0)
    with pytest.raises(SystemExit, match="3"):
        atk.main(["agents", "wait"])
    running = _running_body(json.loads(capsys.readouterr().out))
    assert running["session_id"] == "session-2"
    assert running["label"] == "依頼B"


def test_agents_wait_redelivers_result_after_body_file_failure(
    monkeypatch: pytest.MonkeyPatch,
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """本文ファイルを書けない待機は非0で終わり、再発行した待機が同じ終了行を配送する。

    配送前に終えずに失敗を無視すると本文ファイルの無い行が届き、退避物を削除してから失敗すると結果が失われる。
    """
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    wait_environment.mkdir(parents=True, exist_ok=True)
    terminal = {"status": "completed", "agent_message": "結果本文", "turn_seq": 1}
    (wait_environment / "session-1.json").write_text(json.dumps(terminal), encoding="utf-8")
    original_resolve = managed_temp.resolve_session_temp
    original_create = managed_temp.create_managed_temp

    def fail_create(*_args: Any, **_kwargs: Any) -> pathlib.Path:
        raise managed_temp.ManagedTempError("容量不足")

    setattr_in_managed_temp_modules(monkeypatch, "resolve_session_temp", fail_create)
    setattr_in_managed_temp_modules(monkeypatch, "create_managed_temp", fail_create)
    with pytest.raises(SystemExit) as failed:
        atk.main(["agents", "wait"])
    first = capsys.readouterr()
    assert failed.value.code not in (0, 3)
    assert not first.out
    assert "結果本文のファイルを書けません" in first.err
    assert NEXT_ACTION_PREFIX in first.err

    setattr_in_managed_temp_modules(monkeypatch, "resolve_session_temp", original_resolve)
    setattr_in_managed_temp_modules(monkeypatch, "create_managed_temp", original_create)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])
    delivered = json.loads(capsys.readouterr().out)
    assert pathlib.Path(delivered.pop("agent_message_path")).read_text(encoding="utf-8") == "結果本文"
    assert delivered == {"session_id": "session-1", "status": "completed", "agent_message": terminal["agent_message"]}


@pytest.mark.parametrize(
    ("label", "status", "expected"),
    [
        ("slides-review", "completed", "review"),
        ("lane-01-exec-review", "completed", "review"),
        ("reader-fit-review", "completed", "reader-fit-review"),
        ("lane-01-reader-fit-review", "completed", "reader-fit-review"),
        ("reader-fit-review", "failed", "failed"),
        ("reader-fit-review", "interrupted", "interrupted"),
        ("explore-pyfltr", "completed", None),
        ("slides-review", "failed", "failed"),
        ("slides-review", "interrupted", "interrupted"),
        (None, "completed", None),
    ],
)
def test_agents_wait_guides_review_result_before_deciding_findings(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    label: str | None,
    status: str,
    expected: str | None,
) -> None:
    """labelが`-review`で終わる完了結果だけへ、review-standardsで採否を確定する次の操作を加える。

    失敗と中断の結果は既存の次の操作のままとし、レビュー以外の完了結果へは次の操作を加えない。
    """
    wait_environment.mkdir(parents=True)
    payload: dict[str, Any] = {"status": status, "agent_message": "指摘1件"}
    if label is not None:
        payload["session"] = {"session_id": "session-1", "label": label}
    (wait_environment / "session-1.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    result = json.loads(capsys.readouterr().out.splitlines()[0])
    assert "session" not in result
    next_action = result.get("next_action")
    if expected is None:
        assert next_action is None
    elif expected == "review":
        assert next_action == result_projection.REVIEW_RESULT_NEXT_ACTION
    elif expected == "reader-fit-review":
        assert next_action == result_projection.READER_FIT_REVIEW_RESULT_NEXT_ACTION
        assert "`agent-basics:review-standards`" in next_action
        assert "`reader-fit-review.parent.md`「受領」" in next_action
        assert "reviewee.md" not in next_action
    else:
        assert next_action is not None
        assert next_action != result_projection.REVIEW_RESULT_NEXT_ACTION


@pytest.mark.parametrize("label", ["add-wi", "lane-01-exec-review", "lane-01-reader-fit-review"])
@pytest.mark.parametrize("status", ["completed", "failed", "interrupted"])
@pytest.mark.parametrize(
    "message",
    [
        "完了",
        "本文中の気付いた改善点: は標識ではない",
        "完了\n  気付いた改善点: 反復した\n気付いた改善点: 再読した",
        "完了\n- 気付いた改善点: 箇条書きで報告した",
        "完了\n2) 気付いた改善点: 番号付きで報告した",
        "例:\n```text\n- 気付いた改善点: コード例\n```",
        "例:\n> - 気付いた改善点: 引用した例\n    気付いた改善点: 字下げしたコード例",
    ],
)
def test_agents_wait_relays_improvements_with_existing_guidance(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    label: str,
    status: str,
    message: str,
) -> None:
    wait_environment.mkdir(parents=True)
    payload = {"status": status, "agent_message": message, "next_action": "既存の案内", "session": {"label": label}}
    (wait_environment / "session-1.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    captured = capsys.readouterr()
    result = json.loads(captured.out)
    action = result["next_action"]
    assert "既存の案内" in action
    marked = message.startswith("完了\n")
    assert (result_projection.improvement_result_next_action() in action) is marked
    if marked:
        assert action.count(result_projection.improvement_result_next_action()) == 1
        assert_output_policy("wait_improvement", result_projection.improvement_result_next_action())
    if status == "completed" and label.endswith("-review"):
        if label.endswith("reader-fit-review"):
            assert result_projection.READER_FIT_REVIEW_RESULT_NEXT_ACTION in action
            assert "reviewee.md" not in action
        else:
            assert result_projection.REVIEW_RESULT_NEXT_ACTION in action
    elif status == "failed":
        assert "失敗の種類を確かめる" in action
    elif status == "interrupted":
        assert "中断を要求していない場合" in action
    assert result["agent_message"] == message
    assert pathlib.Path(result["agent_message_path"]).read_text(encoding="utf-8") == message
    assert not captured.err


def test_agents_wait_uses_explicit_root_without_environment(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    results = shared_layout.results_directory("mcp-root", tmp_path)
    _write_own_status(results, [{"session_id": "session-1"}])
    results.mkdir(parents=True, exist_ok=True)
    (results / "session-1.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")

    assert agents_wait.wait_for_result(environment={}, state_root=tmp_path, root_session_id="mcp-root") == 0

    assert json.loads(capsys.readouterr().out) == {"session_id": "session-1", "status": "completed"}


def test_agents_wait_delivers_collected_results_before_reporting_read_failure(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wait_environment.mkdir(parents=True)
    payload = {"session_id": "session-1", "status": "completed"}
    (wait_environment / "session-1.json").write_text(json.dumps(payload), encoding="utf-8")
    unreadable = wait_environment / "session-2.json"
    unreadable.write_text("{不正なJSON", encoding="utf-8")

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    captured = capsys.readouterr()
    assert [json.loads(line) for line in captured.out.splitlines()] == [payload]
    assert not captured.err
    assert not (wait_environment / "session-1.json").exists()
    assert unreadable.exists()

    assert _wait_for_session_1_result(wait_environment) == 6
    captured = capsys.readouterr()
    assert not captured.out
    assert "終了時の結果ファイルを読めません" in captured.err
    assert f"\n{NEXT_ACTION_PREFIX}" in captured.err
    assert "`show`" in captured.err
    assert "本文は未配送です。" in captured.err.partition(f"\n{NEXT_ACTION_PREFIX}")[0]
    assert "`atk agents wait`を再実行してください。" in captured.err


def test_agents_wait_outputs_terminal_result_with_notice_only_session(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """終了時の結果を持つsessionと通知だけを持つsessionが同時にある場合は双方の行を返す。"""
    wait_environment.mkdir(parents=True)
    terminal = {"session_id": "session-1", "status": "completed"}
    (wait_environment / "session-1.json").write_text(json.dumps(terminal), encoding="utf-8")
    _write_own_status(wait_environment, [{"session_id": "session-2"}])
    notices = wait_environment.parent / "notices"
    notices.mkdir(parents=True)
    sent_at = "2026-09-15T00:00:01+00:00"
    (notices / "session-2.1.json").write_text(
        json.dumps({"version": 1, "session_id": "session-2", "sent_at": sent_at, "body": "検査コマンドが未導入"}),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    captured = capsys.readouterr()
    collected_terminal, running = [json.loads(line) for line in captured.out.splitlines()]
    assert collected_terminal == terminal
    assert "atk agents wait" in running.pop("next_action")
    assert running == {
        "session_id": "session-2",
        "status": "running",
        "notices": [{"body": "検査コマンドが未導入"}],
    }
    assert not (wait_environment / "session-1.json").exists()
    assert not any(notices.iterdir())


@pytest.mark.parametrize("mode", ["reply_only", "completes", "disappears"])
def test_wait_displays_recovered_continuation_without_redelivering_result(
    wait_environment: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    _write_own_status(wait_environment, [] if mode == "reply_only" else [{"session_id": "session-3"}])
    ticks = []

    def publish_result(seconds: float) -> None:
        ticks.append(seconds)
        if mode == "disappears":
            _write_own_status(wait_environment, [])
            registry = agents_wait.session_registry
            monkeypatch.setattr(registry, "resolve", lambda *_, **__: registry.SessionResolution(registry.Resolution.TERMINAL))
        else:
            wait_environment.mkdir(parents=True, exist_ok=True)
            (wait_environment / "session-3.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")

    monkeypatch.setattr(agents_wait.time, "sleep", publish_result)
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _: 30)
    monkeypatch.setattr(
        agents_wait.continuation_wait.session_state,
        "read_state",
        lambda _: {
            "agents_server_sessions": {
                identifier: {"owner_agent_id": "main", "pending_observation": False}
                for identifier in ("session-1", "session-2")
            }
        },
    )
    monkeypatch.setattr(
        agents_wait.continuation_wait,
        "continuation_wait_seconds",
        lambda identifier, **_: 42 if identifier == "session-2" else None,
    )
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert bool(ticks) is (mode != "reply_only")
    if mode == "completes":
        assert rows.pop(0) == {"session_id": "session-3", "status": "completed"}
    (row,) = rows
    assert row["session_id"] == "session-2" and row["status"] == "awaiting_reply"
    assert "応答待ち（返却から 42 秒）" in row["next_action"]
    assert "agent_message" not in row


@pytest.mark.parametrize(
    "mode",
    [
        "same",
        "simultaneous",
        "target",
        "branch",
        "stale",
        "restarted",
        "finalized",
        "killed",
        "foreign",
        "malformed",
        "transferred-in",
        "transferred-in-finalized",
        "transferred-in-stopped",
        "transferred-out",
    ],
)
def test_wait_groups_only_current_ready_lanes_for_one_destination(
    wait_environment: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    old_id, new_id = "session-2", "session-3"
    if mode.startswith("transferred-"):
        previous, successor = ("root-session", "other-root") if mode == "transferred-out" else ("other-root", "root-session")
        delegation_ownership.move(
            old_id, previous=previous, successor=successor, source=(previous, f"{previous}.json"), root=tmp_path
        )
    roles = pathlib.Path(agents_wait.__file__).resolve().parents[2] / "skills" / "delegate" / "roles"
    role = roles / "exec.subagent.md"
    worktree = tmp_path / "target"
    ready = "統合準備完了\n統合区分: マージあり"
    existing = {
        "owner_agent_id": "different-owner" if mode == "foreign" else "main",
        "pending_observation": False,
        "kill_requested": mode == "killed",
    }
    monkeypatch.setattr(
        agents_wait.continuation_wait.session_state,
        "read_state",
        lambda owner: (
            {"agents_server_sessions": {old_id: existing}}
            if (owner == "other-root") == mode.startswith("transferred-in")
            else {}
        ),
    )
    original_resolve = session_registry.resolve

    def resolve(identifier: str, **kwargs: Any) -> session_registry.SessionResolution:
        if identifier not in {old_id, new_id}:
            return original_resolve(identifier, **kwargs)
        old = identifier == old_id
        base = worktree if not old or mode != "target" else tmp_path / "other"
        branch = "develop" if not old or mode != "branch" else "other"
        inputs = (
            f"{task_documents.task_prompt_header(role)}\n入力:\n担当種別: レーン担当\n"
            f"レーン識別子: lane-{identifier[-1]}\n統合先worktree: {base}\n統合先branch: {branch}"
        )
        if old and mode == "malformed":
            inputs += "\n廃止済みの入力形式"
        body = "統合完了" if old and mode in {"finalized", "transferred-in-finalized"} else ready
        sequence = 1 if old and mode == "stale" else 2
        info = session_registry.ResumeInfo(
            engine="codex",
            cwd=str(tmp_path),
            model=None,
            effort=None,
            model_type=None,
            launch_kind="delegate",
            turn_seq=2,
            status="completed",
            session_updated_at="2026-09-15T00:00:01+00:00",
            launch_info=session_registry.LaunchInfo(prompt=inputs, final_responses=((sequence, body),)),
        )
        resolution = (
            session_registry.Resolution.RUNNING if old and mode == "restarted" else session_registry.Resolution.TERMINAL
        )
        if old and mode == "transferred-in-stopped":
            resolution = session_registry.Resolution.RELEASED
        return session_registry.SessionResolution(resolution, resume_info=info)

    monkeypatch.setattr(session_registry, "resolve", resolve)
    wait_environment.mkdir(parents=True, exist_ok=True)
    saved = (old_id, new_id) if mode == "simultaneous" else (new_id,)
    for identifier in saved:
        (wait_environment / f"{identifier}.json").write_text(
            json.dumps({"session_id": identifier, "status": "completed"}), encoding="utf-8"
        )
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert next(row for row in rows if row["session_id"] == new_id)["status"] == "completed"
    if mode == "transferred-in":
        (notice,) = [row for row in rows if row["session_id"] == old_id]
        assert notice["status"] == "awaiting_reply"
        assert "agent_message" not in notice and "agent_message_path" not in notice
    if mode in {"transferred-out", "transferred-in-finalized", "transferred-in-stopped"}:
        assert all(row["session_id"] != old_id for row in rows)
    actions = [row["next_action"] for row in rows if "集約候補" in row.get("next_action", "")]
    if mode in {"same", "simultaneous", "transferred-in"}:
        (action,) = actions
        assert str(worktree) in action and "develop" in action
        assert "lane-2" in action and "lane-3" in action and "代表レーンへ" in action
    else:
        assert not actions


@pytest.mark.parametrize(
    ("label", "expected"),
    [("exec-review", "references/reviewee.md"), ("lane-reader-fit-review", "reader-fit-review.parent.md"), ("lane-exec", None)],
)
def test_agents_wait_adds_review_receipt_to_review_session_notice(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    label: str,
    expected: str | None,
) -> None:
    wait_environment.mkdir(parents=True)
    _write_own_status(wait_environment, [{"session_id": "session-2", "label": label}])
    notices = wait_environment.parent / "notices"
    notices.mkdir(parents=True)
    (notices / "session-2.1.json").write_text(
        json.dumps({"version": 1, "session_id": "session-2", "sent_at": "2026-09-15T00:00:01+00:00", "body": "指摘"}),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    (running,) = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    action = running["next_action"]
    assert "atk agents wait" in action
    if expected is None:
        assert "agent-basics:review-standards" not in action
    else:
        assert "agent-basics:review-standards" in action
        assert expected in action

        assert "通知が指摘を含む場合" in action
        assert "指摘を受領した" not in action


@pytest.mark.parametrize("caller", ["orchestrator", "delegated", "plain"])
def test_orchestrator_wait_returns_on_process_loop_signal_only_for_the_orchestrator(
    monkeypatch: pytest.MonkeyPatch,
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caller: str,
) -> None:
    """巡回の統括自身の待機だけが、追加指示で待機対象を残したまま戻る。委譲先などは従来どおり待つ。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi import process_loop_log  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    if caller != "plain":
        monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
        monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "root-session")
    if caller == "orchestrator":
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    if caller == "delegated":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    process_loop_log.append_instruction("公開を急ぐ")
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0.0)
    # 配下の待機は統括の信号では戻らない。信号は統括の待機（process-loop wait）だけが届ける。  # pyfltr: allow-comment
    with pytest.raises(SystemExit) as exited:
        atk.main(["agents", "wait"])
    assert exited.value.code != 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert all(row.get("status") != "process_loop_signal" for row in rows)
    assert process_loop_log.read_instructions() == [process_loop_log.Instruction("公開を急ぐ")]
    with pytest.raises(SystemExit) as exited:
        atk.main(["wi", "process-loop", "wait"])
    assert (exited.value.code == 0) is (caller == "orchestrator")
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    if caller != "orchestrator":
        assert process_loop_log.read_instructions() == [process_loop_log.Instruction("公開を急ぐ")]
        return
    assert [row["status"] for row in rows] == ["process_loop_signal"]
    assert "公開を急ぐ" in rows[0]["agent_message"] and "再実行" in rows[0]["next_action"]
    assert not process_loop_log.read_instructions()
    with pytest.raises(SystemExit, match="3"):
        atk.main(["wi", "process-loop", "wait"])
    assert _running_body(json.loads(capsys.readouterr().out))["session_id"] == "session-1"


@pytest.mark.parametrize("count", [0, 1, 6, 9])
def test_orchestrator_wait_reports_service_load_at_deadline(monkeypatch, wait_environment, capsys, count):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "root-session")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0.0)
    windows = [
        service_load.Window(
            sequence=i,
            started_at=i * 300,
            ended_at=(i + 1) * 300,
            elapsed_seconds=300,
            events=0,
            active_agents_peak=0,
            cpu_seconds=100,
            io_source=None,
            read_count=None,
            write_count=None,
            read_bytes=None,
            write_bytes=None,
        )
        for i in range(1, count + 1)
    ]
    sample = service_load.Snapshot(schema_version=1, generation="test-gen", process="1:2", windows=windows)
    monkeypatch.setattr(progress_service_load, "current_directory", lambda *_args: wait_environment)
    monkeypatch.setattr(service_load, "read_current", lambda *_args, **_kwargs: ("quiet_excessive", sample))
    if count:
        with pytest.raises(SystemExit, match="0"):
            atk.main(["wi", "process-loop", "wait"])
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "process_loop_signal"
        text = result["agent_message"]
        assert f"注意線を超えた: {count}件" in text
        assert text.count("代表: 区間") == 1 and "0イベントで過大" in text
    with pytest.raises(SystemExit, match="3"):
        atk.main(["wi", "process-loop", "wait"])
    assert _running_body(json.loads(capsys.readouterr().out))["session_id"] == "session-1"


def test_process_loop_wait_without_current_conversation_diagnoses_identity_not_empty_targets(
    monkeypatch, wait_environment, capsys
):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "root-session")
    for name in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID"):
        monkeypatch.delenv(name, raising=False)
    _write_own_status(wait_environment, [])
    with pytest.raises(SystemExit, match="4"):
        atk.main(["agents", "wait"])
    result = capsys.readouterr()
    assert not result.out
    assert "現在のClaude Code会話IDを確認できません" in result.err
    assert "待機対象の登録が0件" not in result.err
