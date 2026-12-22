"""SessionEndでの共有状態の回収と、会話破棄時の削除を検証するテスト。"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._common import agents_db, session_state
from agent_toolkit._hooks import session_end_cleanup
from agent_toolkit._testing import fork_runner as _fork_runner
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "hook.py"
_STALE_AGE_SECONDS = 15 * 24 * 60 * 60


@pytest.fixture(autouse=True)
def _isolated_state_root(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """親の状態準備とSessionEnd子プロセスが使う固定保存先をそろえる。"""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")


def _run(payload_text: str, state_dir: pathlib.Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "TMPDIR": str(state_dir),
            "TEMP": str(state_dir),
            "TMP": str(state_dir),
            "XDG_STATE_HOME": str(state_dir / "state"),
            "CLAUDE_CONFIG_DIR": str(state_dir / "claude-config"),
        }
    )
    return _fork_runner.run_script(
        _SCRIPT,
        argv=("session_end_cleanup",),
        input=payload_text,
        env=env,
    )


def _write_state(state_dir: pathlib.Path, session_id: str, *, age_seconds: float = 0.0) -> pathlib.Path:
    del state_dir
    assert session_state.update_state(session_id, lambda _previous: {"active": True})
    path = session_state.state_path(session_id)
    _set_age(path, age_seconds)
    return path


def _write_lock(*, age_seconds: float = 0.0) -> pathlib.Path:
    """全セッションが共有し、状態の有無と期限によらず残す固定lockを作成する。"""
    path = session_state.state_path("unused").parent / ".state.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    _set_age(path, age_seconds)
    return path


def _set_age(path: pathlib.Path, age_seconds: float) -> None:
    if age_seconds <= 0:
        return
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))


def _session_end(session_id: str, reason: str | None = None) -> str:
    payload: dict[str, object] = {"hook_event_name": "SessionEnd", "session_id": session_id}
    if reason is not None:
        payload["reason"] = reason
    return json.dumps(payload)


@pytest.mark.parametrize("reason", ["prompt_input_exit", None])
def test_state_is_preserved_when_session_can_resume(tmp_path: pathlib.Path, reason: str | None) -> None:
    target = _write_state(tmp_path, "target")

    result = _run(_session_end("target", reason=reason), tmp_path)

    assert result.returncode == 0
    assert not result.stdout
    assert not result.stderr
    assert target.exists()


def test_state_is_deleted_when_conversation_is_cleared(tmp_path: pathlib.Path) -> None:
    """会話破棄時は自セッションの状態を削除し、共有ロックと他セッションの状態を残す。"""
    target = _write_state(tmp_path, "target")
    target_lock = _write_lock()
    other = _write_state(tmp_path, "other")

    result = _run(_session_end("target", reason="clear"), tmp_path)

    assert result.returncode == 0
    assert not result.stdout
    assert not result.stderr
    assert not target.exists()
    assert target_lock.exists()
    assert other.exists()


def test_stale_state_is_collected_but_its_lock_is_kept(tmp_path: pathlib.Path) -> None:
    """期限を過ぎた状態ファイルを回収し、固定の共有ロックと新しい状態を残す。"""
    stale = _write_state(tmp_path, "stale", age_seconds=_STALE_AGE_SECONDS)
    shared_lock = _write_lock(age_seconds=_STALE_AGE_SECONDS)
    fresh = _write_state(tmp_path, "fresh")

    result = _run(_session_end("other", reason="logout"), tmp_path)

    assert result.returncode == 0
    assert not stale.exists()
    assert shared_lock.exists()
    assert fresh.exists()


def test_function_hook_requests_are_collected_without_breaking_resume(tmp_path: pathlib.Path) -> None:
    """期限切れの終了要求を回収し、現行IDは再開まで保持してclear時に除く。"""
    directory = tmp_path / "claude-config" / "agent-toolkit-function-hooks"
    directory.mkdir(parents=True)
    stale_marker = directory / "marker-stale.txt"
    stale_request = directory / "request-stale.txt"
    own_marker = directory / "marker-target.txt"
    own_request = directory / "request-target.txt"
    for path in (stale_marker, stale_request, own_marker, own_request):
        path.write_text("ready", encoding="utf-8")
    _set_age(stale_marker, _STALE_AGE_SECONDS)
    _set_age(stale_request, _STALE_AGE_SECONDS)

    result = _run(_session_end("target", reason="prompt_input_exit"), tmp_path)

    assert result.returncode == 0
    assert not result.stderr
    assert not stale_marker.exists()
    assert not stale_request.exists()
    assert own_marker.exists()
    assert own_request.exists()

    cleared = _run(_session_end("target", reason="clear"), tmp_path)
    assert cleared.returncode == 0
    assert not own_marker.exists()
    assert not own_request.exists()


def test_shared_lock_is_preserved_without_any_state(tmp_path: pathlib.Path) -> None:
    """共有ロックは状態JSONが存在せず、期限を過ぎても回収しない。"""
    shared_lock = _write_lock(age_seconds=_STALE_AGE_SECONDS)

    result = _run(_session_end("other", reason="logout"), tmp_path)

    assert result.returncode == 0
    assert shared_lock.exists()


def _run_codex_session_end_without_output(tmp_path: pathlib.Path) -> None:
    """Codexの`reason: other`のSessionEndを`codex-session`で実行し、出力なしの正常終了を確かめる。"""
    payload = json.dumps(
        {
            "hook_event_name": "SessionEnd",
            "session_id": "codex-session",
            "reason": "other",
            "turn_id": "turn-1",
        }
    )

    result = _run(payload, tmp_path)

    assert result.returncode == 0
    assert not result.stdout
    assert not result.stderr


def test_codex_other_reason_keeps_own_expired_state(tmp_path: pathlib.Path) -> None:
    """自セッションの状態は期限を過ぎていても残し、別セッションの期限切れは回収する。"""
    own = _write_state(tmp_path, "codex-session", age_seconds=_STALE_AGE_SECONDS)
    own_lock = _write_lock(age_seconds=_STALE_AGE_SECONDS)
    stale = _write_state(tmp_path, "stale", age_seconds=_STALE_AGE_SECONDS)
    _run_codex_session_end_without_output(tmp_path)
    assert own.exists()
    assert own_lock.exists()
    assert not stale.exists()


def test_own_expired_state_is_deleted_when_conversation_is_cleared(tmp_path: pathlib.Path) -> None:
    """会話破棄時は、自セッションの期限切れ状態も削除する。"""
    own = _write_state(tmp_path, "target", age_seconds=_STALE_AGE_SECONDS)

    result = _run(_session_end("target", reason="clear"), tmp_path)

    assert result.returncode == 0
    assert not result.stderr
    assert not own.exists()


def test_missing_state_is_success(tmp_path: pathlib.Path) -> None:
    result = _run(_session_end("missing", reason="clear"), tmp_path)
    assert result.returncode == 0
    assert not result.stdout
    assert not result.stderr


@pytest.mark.parametrize(
    "payload_text",
    [
        "{",
        "[]",
        json.dumps({"hook_event_name": "Other", "session_id": "sid", "reason": "clear"}),
        json.dumps({"hook_event_name": "SessionEnd", "session_id": "", "reason": "clear"}),
    ],
)
def test_invalid_payload_is_ignored(tmp_path: pathlib.Path, payload_text: str) -> None:
    state = _write_state(tmp_path, "sid")
    result = _run(payload_text, tmp_path)
    assert result.returncode == 0
    assert not result.stdout
    assert not result.stderr
    assert state.exists()


def test_expiry_sweep_runs_once_per_interval(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """期限切れ状態の回収は1日1回に限り、間隔内のSessionEndでは回収しない。"""
    payload = {"hook_event_name": "SessionEnd", "session_id": "ending", "reason": "other"}
    assert _run_hook_in_process("session_end_cleanup", payload).returncode == 0
    stale = _write_state(tmp_path, "stale", age_seconds=_STALE_AGE_SECONDS)
    assert _run_hook_in_process("session_end_cleanup", payload).returncode == 0
    assert stale.exists()
    later = time.time() + 25 * 60 * 60
    monkeypatch.setattr(time, "time", lambda: later)
    assert _run_hook_in_process("session_end_cleanup", payload).returncode == 0
    assert not stale.exists()


def test_delete_failure_is_silent_and_fails_open(tmp_path: pathlib.Path) -> None:
    # 状態パスをディレクトリにしてunlinkを失敗させる。
    state_path = session_state.state_path("sid")
    state_path.mkdir(parents=True)
    result = _run(_session_end("sid", reason="clear"), tmp_path)
    assert result.returncode == 0
    assert not result.stdout
    assert not result.stderr
    assert state_path.is_dir()


@pytest.mark.parametrize("stage", ["shared-sweep", "function-hook-sweep"])
def test_maintenance_failure_has_no_model_output(monkeypatch, stage):

    def fail(*_args, **_kwargs):
        raise OSError("保守の故障注入")

    if stage == "shared-sweep":
        monkeypatch.setattr(session_end_cleanup.shared_sweep, "sweep_stale_shared_state", fail)
    else:
        monkeypatch.setattr(session_end_cleanup, "sweep_function_hook_files", fail)
    result = _run_hook_in_process("session_end_cleanup", {"hook_event_name": "SessionEnd", "session_id": "maintenance"})
    assert result.returncode == 0
    assert not result.stdout and not result.stderr


@pytest.mark.parametrize("reason", [None, "clear", "prompt_input_exit", "logout", "other"])
def test_session_scoped_managed_temp_survives_session_end(
    tmp_path: pathlib.Path,
    reason: str | None,
) -> None:
    target = managed_temp.resolve_session_temp("target")
    (target / "handoff.md").write_text("記録", encoding="utf-8")

    result = _run(_session_end("target", reason=reason), tmp_path)

    assert result.returncode == 0
    assert (target / "handoff.md").read_text(encoding="utf-8") == "記録"
    assert managed_temp.resolve_session_temp("target") == target


def test_runner_agent_keeps_its_regenerable_files_until_its_result_is_collected(monkeypatch: pytest.MonkeyPatch) -> None:
    """SessionEndは担当のturnごとに届くため、続きのturnが使う環境を消さない。  pyfltr: allow-comment"""
    cleaned: list[pathlib.Path] = []
    monkeypatch.setattr(
        session_end_cleanup.resources, "cleanup_regenerable", lambda area, **_options: cleaned.append(area) or {"retained": []}
    )
    monkeypatch.setattr(session_end_cleanup.sweep, "has_live_owner", lambda _area: False)
    area = managed_temp.resolve_session_temp("worker")
    with agents_db.connect() as connection:
        request = agents_db.create(
            connection,
            agent_id="a2-worker",
            owner_root="root",
            owner_writer="root.json",
            launcher=None,
            parent_id=None,
            cwd=str(area),
            caller={},
            plugin_root="",
            launch={},
            row={"turn_seq": 1, "status": "running"},
        )
        agents_db.update(connection, "a2-worker", state="active", conv_id="worker", opening=request)
        session_end_cleanup.main(_session_end("worker"))
        agents_db.answer(connection, request, {})
        agents_db.finish_turn(connection, "a2-worker", turn_seq=1, row={"turn_seq": 1, "status": "completed"}, result={})
        session_end_cleanup.main(_session_end("worker"))
        assert cleaned == []
        agents_db.consume(connection, [report["id"] for report in agents_db.pending_reports(connection, ["a2-worker"])])
    session_end_cleanup.main(_session_end("worker"))
    assert cleaned == [area]
