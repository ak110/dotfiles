"""待機CLIの活動時刻・通知・動的対象を検証する。"""

import contextlib
import datetime
import json
import pathlib
import re
from typing import TYPE_CHECKING

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    result_types,
    state,
    status_rows,
    turn_state,
    wait_status,
    wait_targets,
)
from agent_toolkit._common import display_time
from agent_toolkit._testing import legacy_registry
from agent_toolkit._testing.agents_wait_support import (
    _publish_result_on_sleep,
    _running_body,
    _wait_for_session_1_result,
    _write_own_status,
)
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait


def test_agents_wait_reports_seconds_since_output_on_timeout(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """待機上限の応答はsessionの活動時刻と最新テキスト出力時刻を別項目で返し、再待機の操作を示す。"""
    output_updated_at = "2026-09-09T00:00:00+00:00"
    updated_at = "2099-01-01T00:00:00+00:00"
    _write_own_status(
        wait_environment,
        [
            {"session_id": "session-1", "status": "running", "output_updated_at": output_updated_at, "updated_at": updated_at},
            {"session_id": "session-2", "status": "running", "updated_at": output_updated_at},
            {"session_id": "session-3", "status": "completed"},
        ],
    )

    with pytest.raises(SystemExit, match="3"):
        atk.main(["agents", "wait"])

    response = json.loads(capsys.readouterr().out)
    assert {"output_updated_at", "updated_at", "seconds_since_output"}.isdisjoint(response)
    assert response["seconds_since_activity"] == 0
    assert response["summary"] == {"running": 1, "idle": 1}
    assert "atk agents wait" in response["next_action"]


def test_agents_wait_reports_seconds_since_start_on_timeout(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """待機上限の応答は状態投影か登録簿の開始時刻から各対象の経過を示す。  pyfltr: allow-comment"""
    started_at = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=3600)).isoformat()
    _write_own_status(wait_environment, [{"session_id": "session-1", "started_at": started_at}])
    legacy_registry.publish(
        "session-2",
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd="/work",
        started_at=(datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=600)).isoformat(),
        state_root=wait_environment.parents[2],
    )
    wait_targets.retain_wait_targets("root-session", "root.json", ["session-2"], wait_environment.parents[2])

    with pytest.raises(SystemExit, match="3"):
        atk.main(["agents", "wait"])

    response = json.loads(capsys.readouterr().out)
    assert response["session_id"] == "session-1"
    assert 3600 <= response["seconds_since_start"] < 3700
    next_action = response["next_action"]
    assert re.search(r"session-1 36\d\d秒", next_action)
    assert re.search(r"session-2 6\d\d秒", next_action)
    assert "見込み" in next_action
    assert "成果物の側" in next_action
    assert "atk agents wait" in next_action


@pytest.mark.parametrize(
    ("sessions", "expected"),
    [
        ([None], {"status": "running"}),
        (
            [{"session_id": "session-1", "started_at": "2026-09-09T00:00:00"}],
            {"session_id": "session-1", "status": "running"},
        ),
    ],
    ids=["non-dict-session", "naive-started-at"],
)
def test_agents_wait_omits_unreadable_output_activity_on_timeout(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    sessions: list[object],
    expected: dict[str, str],
) -> None:
    _write_own_status(wait_environment, sessions)

    with pytest.raises(SystemExit, match="3"):
        atk.main(["agents", "wait"])

    response = json.loads(capsys.readouterr().out)
    assert "summary" not in response
    assert _running_body(response) == expected


def test_agents_wait_returns_stall_notice_after_threshold(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """長時間出力されないsessionは待機上限応答へ停滞候補を付ける。"""
    _write_own_status(
        wait_environment,
        [{"session_id": "session-1", "started_at": "2000-01-01T00:00:00+00:00", "output_updated_at": None}],
    )

    with pytest.raises(SystemExit, match="3"):
        atk.main(["agents", "wait"])

    response = json.loads(capsys.readouterr().out)
    assert "output_updated_at" not in response
    assert response["seconds_since_activity"] >= state.STALL_NOTICE_SECONDS


def test_agents_wait_keeps_waiting_after_stall_threshold(
    monkeypatch: pytest.MonkeyPatch,
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """停滞候補の診断後も待機を続け、次の周回で終了時の結果を回収する。"""
    _write_own_status(wait_environment, [{"session_id": "session-1", "updated_at": "2000-01-01T00:00:00+00:00"}])
    last_value = state.STALL_NOTICE_SECONDS + 1.0
    monotonic_values = iter((0.0, 1.0, last_value))
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: state.STALL_NOTICE_SECONDS + 100.0)
    monkeypatch.setattr(agents_wait.time, "monotonic", lambda: next(monotonic_values, last_value))

    monkeypatch.setattr(agents_wait.time, "sleep", _publish_result_on_sleep(wait_environment))

    assert _wait_for_session_1_result(wait_environment) == 0
    response = json.loads(capsys.readouterr().out)
    assert "summary" not in response
    assert response == {"status": "completed", "session_id": "session-1"}


def test_agents_wait_notices_response_reports_seconds_since_output(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_updated_at = "2026-09-09T00:00:00+00:00"
    updated_at = "2099-01-01T00:00:00+00:00"
    _write_own_status(
        wait_environment,
        [{"session_id": "session-1", "output_updated_at": output_updated_at, "updated_at": updated_at}],
    )
    notices = wait_environment.parent / "notices"
    notices.mkdir()
    (notices / "session-1.1.json").write_text(
        json.dumps({"version": 1, "session_id": "session-1", "sent_at": output_updated_at, "body": "通知"}),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    response = json.loads(capsys.readouterr().out)
    assert {"output_updated_at", "updated_at", "seconds_since_output"}.isdisjoint(response)
    assert response["seconds_since_activity"] == 0


def test_agents_wait_stall_uses_activity_not_text_output(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_own_status(
        wait_environment,
        [
            {
                "session_id": "session-1",
                "started_at": "2000-01-01T00:00:00+00:00",
                "output_updated_at": "2000-01-01T00:00:00+00:00",
                "updated_at": "2099-01-01T00:00:00+00:00",
            }
        ],
    )

    with pytest.raises(SystemExit, match="3"):
        atk.main(["agents", "wait"])

    response = json.loads(capsys.readouterr().out)
    assert "seconds_since_output" not in response
    assert response["seconds_since_activity"] == 0


def test_agents_wait_adds_notices_to_terminal_result(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wait_environment.mkdir(parents=True)
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "completed"}])
    payload = {"session_id": "session-1", "status": "completed", "turn_seq": 2}
    (wait_environment / "session-1.json").write_text(json.dumps(payload), encoding="utf-8")
    notices = wait_environment.parent / "notices"
    notices.mkdir()
    notice = {
        "version": 1,
        "session_id": "session-1",
        "sent_at": "2026-09-07T00:00:01+00:00",
        "body": "終了時の通知",
    }
    (notices / "session-1.1.json").write_text(json.dumps(notice), encoding="utf-8")

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    payload.pop("turn_seq")
    payload["notices"] = [{"body": notice["body"]}]
    response = json.loads(capsys.readouterr().out)
    assert "summary" not in response
    assert response == payload
    assert not (wait_environment / "session-1.json").exists()
    assert not any(notices.iterdir())


def test_agents_wait_logs_targets_and_collection_without_result_body(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """待機対象の由来と回収主体を記録し、結果本文をログへ含めない。"""
    wait_environment.mkdir(parents=True)
    payload = {"status": "completed", "agent_message": "秘密の結果本文"}
    (wait_environment / "session-1.json").write_text(json.dumps(payload), encoding="utf-8")

    assert _wait_for_session_1_result(wait_environment) == 0

    assert json.loads(capsys.readouterr().out)["agent_message"] == "秘密の結果本文"
    log_text = (wait_environment.parents[2] / "agents-server.log").read_text(encoding="utf-8")
    assert "wait_start targets=session-1 origins=session-1:result" in log_text
    assert "collector=atk-agents-wait" in log_text
    assert "reason=collected count=1 session_ids=session-1" in log_text
    assert "秘密の結果本文" not in log_text


def test_agents_wait_collects_dynamic_target_under_owner_lock(
    monkeypatch: pytest.MonkeyPatch,
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """書込主体の単一ロックを保持したまま追加対象を待機集合へ加える。"""
    _write_own_status(wait_environment, [{"session_id": "session-1"}])
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 10.0)
    last_value = 1.0
    monotonic_values = iter((0.0, 0.0, last_value))
    monkeypatch.setattr(agents_wait.time, "monotonic", lambda: next(monotonic_values, last_value))

    def change_targets(_seconds: float) -> None:
        _write_own_status(wait_environment, [{"session_id": "session-1"}, {"session_id": "session-2"}])
        wait_environment.mkdir(parents=True, exist_ok=True)
        (wait_environment / "session-2.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")

    monkeypatch.setattr(agents_wait.time, "sleep", change_targets)
    assert _wait_for_session_1_result(wait_environment) == 0

    response = json.loads(capsys.readouterr().out)
    assert (response["status"], response["session_id"]) == ("completed", "session-2")
    log_text = (wait_environment.parents[2] / "agents-server.log").read_text(encoding="utf-8")
    assert "wait_target_added session_id=session-2" in log_text


def _codex_retrying(first_at: str) -> dict[str, object]:
    return {
        "session_id": "session-1",
        "engine": "codex",
        "updated_at": "2000-01-01T00:00:00+00:00",
        "api_error": {"type": "responseStreamDisconnected", "http_status": None, "first_at": first_at},
    }


def _seconds_ago(seconds: float) -> str:
    return (datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=seconds)).isoformat()


def test_agents_wait_notifies_long_codex_api_retry_once_per_retry(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first_at = _seconds_ago(state.API_RETRY_NOTICE_SECONDS + 60)
    _write_own_status(wait_environment, [_codex_retrying(first_at)])

    assert _wait_for_session_1_result(wait_environment) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["status"] == "running"
    assert response["api_error"]["elapsed_seconds"] >= state.API_RETRY_NOTICE_SECONDS
    assert "kill" in response["next_action"] and "handoff_from" in response["next_action"]

    with pytest.raises(SystemExit, match="3"):
        atk.main(["agents", "wait"])
    assert "handoff_from" not in json.loads(capsys.readouterr().out)["next_action"]

    _write_own_status(wait_environment, [_codex_retrying(_seconds_ago(state.API_RETRY_NOTICE_SECONDS + 5))])
    assert _wait_for_session_1_result(wait_environment) == 0
    assert "handoff_from" in json.loads(capsys.readouterr().out)["next_action"]


def _usage_limited(
    cwd: pathlib.Path, first_at: str, engine: str = "claude", *, switching: bool = False
) -> result_types.SessionRow:
    session = state.SessionState("session-1", str(cwd), engine=engine, status="running")
    result = {"status": "failed", "error": {}, "agent_message": ""}
    session.hold_result(turn_state.ClaudeConnectionWait(result) if switching else turn_state.UsageLimitWait(result, 100))
    session.api_error = {
        "type": "usage_limit",
        "http_status": 429,
        "first_at": first_at,
        "count": 1,
        "limit_type": "five_hour",
        "resets_at": "2026-12-12T05:00:00+00:00",
    }
    return status_rows._serialize_session(session)


def test_agents_wait_reports_a_usage_limit_hold_at_once_and_only_once_per_hold(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """保留開始時に利用上限の種類・解除予定・次の操作を1回だけ返す。  pyfltr: allow-comment"""
    assert agents_wait._poll_seconds(float("inf")) <= 5.0, "再確認の周期は最大5秒"
    first_at = _seconds_ago(1)
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    polls: list[float] = []

    def enter_hold(seconds: float) -> None:
        assert not polls
        polls.append(seconds)
        _write_own_status(wait_environment, [_usage_limited(wait_environment.parent, first_at)])

    with monkeypatch.context() as patch:
        patch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 30.0)
        patch.setattr(agents_wait.agents_wait_changes, "observe", lambda *_args, **_kwargs: contextlib.nullcontext())
        patch.setattr(agents_wait.time, "sleep", enter_hold)
        assert _wait_for_session_1_result(wait_environment) == 0
    assert len(polls) == 1 and 0 < polls[0] <= 5.0
    response = json.loads(capsys.readouterr().out)
    assert (response["session_id"], response["status"]) == ("session-1", "running")
    assert response["usage_limit"] == {
        "limit_type": "five_hour",
        "resets_at": display_time.local_iso("2026-12-12T05:00:00+00:00"),
    }
    assert "`atk agents wait`を再実行する" in response["next_action"]
    assert "同じ作業を二重に動かさないよう`kill`で止めてから" in response["next_action"]

    with pytest.raises(SystemExit, match="3"):
        atk.main(["agents", "wait"])
    timeout = capsys.readouterr()
    assert not timeout.err
    row = json.loads(timeout.out)
    assert row["status"] == "running"
    assert "usage_limit" not in row
    assert f"{display_time.format_display_iso('2026-12-12T05:00:00+00:00')}に解除予定" in row["next_action"]
    assert "同じ作業を二重に動かさないよう`kill`で止めてから" in row["next_action"]
    assert "成果物の側" not in row["next_action"]

    _write_own_status(wait_environment, [_usage_limited(wait_environment.parent, _seconds_ago(0))])
    assert _wait_for_session_1_result(wait_environment) == 0
    assert "usage_limit" in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(("engine", "switching"), [("codex", False), ("claude", True)])
def test_agents_wait_does_not_announce_non_claude_recovery_wait(
    wait_environment: pathlib.Path, capsys: pytest.CaptureFixture[str], engine: str, switching: bool
) -> None:
    _write_own_status(wait_environment, [_usage_limited(wait_environment.parent, _seconds_ago(1), engine, switching=switching)])
    assert _wait_for_session_1_result(wait_environment) == 3
    response = json.loads(capsys.readouterr().out)
    assert response["api_error"]["type"] == "usage_limit"
    assert "usage_limit" not in response
    assert ("解除予定" in response["next_action"]) == (engine == "codex")


def test_timeout_guides_waiting_and_active_sessions_without_basing_hold_on_elapsed_time(
    wait_environment: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    held = _usage_limited(wait_environment.parent, _seconds_ago(100), "codex")
    assert isinstance(held["api_error"], dict)
    del held["api_error"]["resets_at"]
    held.update(session_id="session-2", started_at=_seconds_ago(3600))
    active = {"session_id": "session-1", "status": "running", "started_at": _seconds_ago(600)}
    _write_own_status(wait_environment, [active, held])
    assert _wait_for_session_1_result(wait_environment) == 3
    captured = capsys.readouterr()
    assert not captured.err
    row = json.loads(captured.out)
    assert row["session_id"] == "session-1", "代表の応答を保留担当に変えない"
    action = row["next_action"]
    assert "session-2: Codexの利用上限" in action
    assert "解除予定は不明" in action and "同じセッションで解除を待つ" in action
    assert "同じ作業を二重に動かさないよう`kill`で止めてから" in action
    assert "保留中以外の担当（session-1）" in action and "成果物の側" in action
    assert re.search(r"session-1 6\d\d秒", action) and not re.search(r"session-2 \d+秒", action)


def test_agents_wait_does_not_notify_short_codex_api_retry(
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_own_status(wait_environment, [_codex_retrying(_seconds_ago(state.API_RETRY_NOTICE_SECONDS - 60))])

    with pytest.raises(SystemExit, match="3"):
        atk.main(["agents", "wait"])
    response = json.loads(capsys.readouterr().out)
    assert "api_error" in response
    assert "handoff_from" not in response["next_action"]


def test_agents_wait_reuses_diagnostic_projection_for_many_targets(
    wait_environment: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first_at = _seconds_ago(state.API_RETRY_NOTICE_SECONDS + 60)
    path = _write_own_status(
        wait_environment,
        [{"session_id": f"session-{index:02d}"} for index in range(32)]
        + [{**_codex_retrying(first_at), "session_id": "session-z", "label": "retrying"}],
    )
    reads = 0
    original = wait_status.read_sessions

    def read(candidate: pathlib.Path) -> list[wait_status.SessionRecord] | None:
        nonlocal reads
        if candidate == path:
            reads += 1
        return original(candidate)

    monkeypatch.setattr(wait_status, "read_sessions", read)
    assert _wait_for_session_1_result(wait_environment) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["session_id"] == "session-z"
    assert response["label"] == "retrying"
    assert "handoff_from" in response["next_action"]
    assert reads < 8


def test_retry_diagnosis_prefers_first_valid_row_and_reads_again_next_pass(tmp_path: pathlib.Path) -> None:
    invalid, first, later = (tmp_path / name for name in ("invalid.json", "first.json", "later.json"))
    cleared = {"session_id": "session-1", "engine": "codex"}
    retry = _codex_retrying(_seconds_ago(300))
    invalid.write_text(json.dumps({"version": 1, "sessions": [retry, None]}), encoding="utf-8")
    first.write_text(json.dumps({"version": 1, "sessions": [cleared, retry]}), encoding="utf-8")
    later.write_text(json.dumps({"version": 1, "sessions": [retry]}), encoding="utf-8")

    paths = [invalid, first, later]
    snapshot = wait_status.WaitRetryStatus(paths)
    assert snapshot.find("session-1") == cleared
    assert snapshot.find("unknown") is None
    first.write_text(json.dumps({"version": 1, "sessions": []}), encoding="utf-8")
    assert snapshot.find("session-1") == cleared
    assert wait_status.WaitRetryStatus(paths).find("session-1") == retry


if TYPE_CHECKING:
    from agent_toolkit._agents_server import wait_journal

    agents_wait._activity_summary([{"status": "running"}])
    agents_wait._activity_summary([{"status": "failed"}])  # ty: ignore[invalid-argument-type]
    wait_journal.WrittenEntry(seq=1, at="", keys=["k"], recipient=None, row={})
    wait_journal.WrittenEntry(seq=1, keys=["k"], recipient=None, row={})  # ty: ignore[missing-typed-dict-key]
