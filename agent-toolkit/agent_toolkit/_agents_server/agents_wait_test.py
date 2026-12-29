import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    result_projection,
    shared_layout,
    shared_roots,
    state,
    wait_output,
)
from agent_toolkit._atk import managed_temp
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing.agents_wait_support import _running_body, _wait_for_session_1_result, _write_own_status
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules
from agent_toolkit._testing.output_policy_support import assert_output_policy
from agent_toolkit._testing.runner_support import add_child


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
    assert "`atk agents send-message`" in next_action
    assert "作業を巻き取る" in next_action
    assert "handoff_from" not in next_action
    assert not captured.err
    assert not (wait_environment / "session-1.json").exists()
    assert not (wait_environment / "session-2.json").exists()


@pytest.mark.parametrize("body_args", [[], ["--body"]], ids=["positional", "option"])
def test_agy_shell_waits_for_child_and_notifies_its_parent(
    body_args: list[str],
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
            atk.main(["agents", "wait", "grandchild"])
        assert "終了行: session_id=grandchild label=なし status=completed" in capsys.readouterr().out
        with pytest.raises(SystemExit, match="^0$"):
            atk.main(["agents", "notify", *body_args, "委譲先から親への連絡"])
        (notice,) = shared_layout.notices_directory(root, tmp_path).glob("agy-conv.*.json")
        capsys.readouterr()
    (wait_environment / "agy-conv.json").write_text(
        json.dumps({"session_id": "agy-conv", "status": "completed", "owner_status_file": "root.json"}), encoding="utf-8"
    )
    with pytest.raises(SystemExit, match="^0$"):
        atk.main(["agents", "wait", "agy-conv"])
    output = json.loads(capsys.readouterr().out)
    assert output["session_id"] == "agy-conv"
    (notice_row,) = output["notices"]
    assert "委譲先から親への連絡" in notice_row["body"]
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
    wait_environment.mkdir(parents=True)
    payload = {"status": "failed", "agent_message": "進捗全文", "engine": engine, "error": error, "turn_seq": turn_seq}
    (wait_environment / "predecessor.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])
    result = json.loads(capsys.readouterr().out)
    action = result["next_action"]
    if handoff:
        assert "--handoff-from predecessor" in action
        assert "send-message" not in action
    else:
        assert "`atk agents send-message`" in action
        assert "--handoff-from" not in action
    assert result["agent_message"] == "進捗全文"


def test_wait_result_preserves_started_model() -> None:
    session = state.SessionState(
        "session-1", "/workspace", engine="claude", model="opus", effort="high", model_type="claude:opus/high"
    )
    session.status = "completed"
    session.agent_message = "完了"
    payload = state.terminal_result_payload(session)
    assert wait_output.public_wait_response(payload) == {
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
    assert "summary" not in delivered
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
        assert "レビューイーの採否と修正" not in next_action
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
            assert "レビューイーの採否と修正" not in action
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

    response = json.loads(capsys.readouterr().out)
    assert (response["status"], response["session_id"]) == ("completed", "session-1")


def test_wait_keeps_runner_result_when_legacy_result_is_unreadable(
    wait_environment: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_child("a2-completed", None, status="completed", label="調査")
    wait_environment.mkdir(parents=True)
    (wait_environment / "session-2.json").write_text("{不正なJSON", encoding="utf-8")

    assert agents_wait.wait_for_result() == 0
    captured = capsys.readouterr()
    assert not captured.err
    row = json.loads(captured.out)
    assert (row["session_id"], row["agent_message"]) == ("a2-completed", "結果")
    assert agents_wait.wait_for_result() == 6
    assert not capsys.readouterr().out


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
    (row,) = [json.loads(line) for line in captured.out.splitlines()]
    assert "summary" not in row
    assert row == payload
    assert not captured.err
    assert not (wait_environment / "session-1.json").exists()
    assert unreadable.exists()

    assert _wait_for_session_1_result(wait_environment) == 6
    captured = capsys.readouterr()
    assert not captured.out
    assert "終了時の結果ファイルを読めません" in captured.err
    assert f"\n{NEXT_ACTION_PREFIX}" in captured.err
    assert "`atk agents show <session_id>`" in captured.err
    assert "本文は未配送です。" in captured.err.partition(f"\n{NEXT_ACTION_PREFIX}")[0]
    assert "`atk agents wait`を再実行してください。" in captured.err


def test_agents_wait_outputs_terminal_result_with_notice_only_session(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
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
    assert "summary" not in collected_terminal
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
    monkeypatch.setattr(agents_wait.agents_db, "receivable", lambda *_args, **_kwargs: {"session-1": False, "session-2": False})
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
        first = rows.pop(0)
        assert (first["session_id"], first["status"]) == ("session-3", "completed")
    (row,) = rows
    assert row["session_id"] == "session-2" and row["status"] == "awaiting_reply"
    assert "応答待ち（返却から 42 秒）" in row["next_action"]
    assert "agent_message" not in row


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("exec-review", "レビューイーの採否と修正"),
        ("lane-reader-fit-review", "reader-fit-review.parent.md"),
        ("lane-exec", None),
    ],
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
