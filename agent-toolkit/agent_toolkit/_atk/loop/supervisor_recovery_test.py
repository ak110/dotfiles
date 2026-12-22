"""外部の操作が失敗する間もスーパーバイザーが終わらず、停止要求に従い、起動直後の終了を取りこぼさない振る舞い。

組み合わせの網羅は`supervisor_interleaving_test`が確かめる。  pyfltr: allow-comment
"""

from __future__ import annotations

import datetime
import errno
import json
import os
import pathlib
import time
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from agent_toolkit._agents_server import shared_sweep, wait_journal
from agent_toolkit._atk import candidate_exclusions, payg_launch
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import claude_quota_guard, codex_reserve, quota_failure


class _Ops(FakeOps):
    def __init__(self, tmp_path: pathlib.Path) -> None:
        super().__init__(tmp_path)
        self.refused = False
        self.early_end = False
        """監査役の起動に`pending`と答え、次の照会までに監査役が失敗で終わる。  pyfltr: allow-comment"""

    def start(self, key: str, arguments: supervisor_records.LaunchArguments) -> supervisor_records.Launch:
        if self.refused:
            raise ConnectionRefusedError(111, "Connection refused")
        launch = super().start(key, arguments)
        if key.startswith("audit:") and self.early_end and launch.session_id:
            self.early_end = False
            self.status[launch.session_id] = "failed"
            self.end(launch.session_id, "failed")
            return supervisor_records.Launch("pending")
        return launch


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> _Ops:
    return _Ops(tmp_path)


def test_refused_launch_query_keeps_the_attempt_and_notifies_once(tmp_path: pathlib.Path, ops: _Ops) -> None:
    """2026-12-10、起動の照会の接続拒否でプロセスごと終わり、休止や待ちのたびに繰り返した。  pyfltr: allow-comment"""
    ops.refused = True
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    end = NOW + 2 * supervisor_records.FAILURE_NOTICE_SECONDS
    at = NOW
    while at <= end:
        assert supervisor.step(at, "gen-1") == "continue"
        at += 30
    assert supervisor.state.launch_attempt == 0 and not supervisor.state.failures
    assert len(ops.notified) == 1 and "起動照会" in ops.notified[0]
    assert supervisor.retries_at_check_interval()

    ops.refused = False
    supervisor.step(at, "gen-1")
    assert ops.started == ["orchestrator:0"] and supervisor.state.orchestrator == "orch-1"
    assert not supervisor.retries_at_check_interval()


def test_unexpected_error_returns_to_the_saved_state(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")

    def broken() -> None:
        raise KeyError("壊れた記録")

    with monkeypatch.context() as patch:
        patch.setattr(ops, "read_service_load", broken)
        assert supervisor.step(NOW + 10, "gen-1") == "continue"
        assert "壊れた記録" in capsys.readouterr().err
        (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
        assert supervisor.step(NOW + 40, "gen-1") == "stop"
    supervisor.step(NOW + 70, "gen-1")
    assert len(ops.sent) == 1 and "worker-a" in ops.sent[0][1]
    assert sv.STEP not in supervisor.state.failure_streaks


def _usage_wait(supervisor: sv.Supervisor, ops: _Ops, orchestrator: str) -> None:
    del supervisor
    ops.quota[orchestrator] = quota_failure.Failure(quota_failure.USAGE_LIMIT, waits=True, engine="claude")


def _launch_refused(supervisor: sv.Supervisor, ops: _Ops, orchestrator: str) -> None:
    ops.status[orchestrator] = "failed"
    ops.refused = True
    assert supervisor.step(NOW + 5, "gen-1") == "continue" and supervisor.state.pending_handoff is not None


def _just_failed(supervisor: sv.Supervisor, ops: _Ops, orchestrator: str) -> None:
    del supervisor
    ops.status[orchestrator] = "failed"


def _unreachable(supervisor: sv.Supervisor, ops: _Ops, orchestrator: str) -> None:
    ops.status[orchestrator] = sv.UNREACHABLE
    (supervisor.directory / "stop.json").write_text("{}", encoding="utf-8")
    assert supervisor.step(NOW + 5, "gen-1") == "continue", "1回の照会の失敗ではturnの途中かもしれない"


@pytest.mark.parametrize("arrange", [_usage_wait, _launch_refused, _just_failed, _unreachable])
def test_stop_request_is_honored_whenever_no_model_turn_is_running(
    tmp_path: pathlib.Path, ops: _Ops, arrange: Callable[[sv.Supervisor, _Ops, str], None]
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    arrange(supervisor, ops, orchestrator)
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    assert supervisor.step(NOW + 10, "gen-1") == "stop"
    assert ops.started == ["orchestrator:0"], "停止要求の後に後任を起動しない"


def test_audit_that_ends_before_its_launch_is_confirmed_is_received_as_a_failure(
    tmp_path: pathlib.Path, ops: _Ops, capsys: pytest.CaptureFixture[str]
) -> None:
    """2026-12-09、枠切れで数秒で失敗した監査役3件を、1時間後に時間切れと記録した。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.early_end = True
    start = NOW + supervisor_records.AUDIT_INTERVAL_SECONDS
    supervisor.step(start, "gen-1")
    supervisor.step(start + 30, "gen-1")
    supervisor.step(start + 60, "gen-1")
    assert "結果を返さずに終わった（状態 failed）" in capsys.readouterr().out
    assert supervisor.state.audit_session is None and ops.stopped == ["orch-2"]
    ops.status[orchestrator] = "completed"
    supervisor.step(start + 90, "gen-1")
    assert not any("orch-2" in text for _, text in ops.sent), "監査役の終了を担当の終了として渡さない"


def test_guarded_claude_is_retried_at_its_release(tmp_path: pathlib.Path, ops: _Ops) -> None:
    """2026-12-10、週次枠の保護が約20分後に解ける見込みでも30分外し、その間オーケストレーターが不在だった。

    pyfltr: allow-comment
    """
    release = NOW + 1140

    def served(_key: str, _arguments: Mapping[str, Any]) -> supervisor_records.Launch | None:
        if current >= release:
            return None
        resets_at = datetime.datetime.fromtimestamp(release, datetime.UTC).isoformat()
        excluded = [
            {"engine": "claude", "reason": claude_quota_guard.REASON_PREFIX, "resets_at": resets_at},
            {"engine": "codex", "reason": codex_reserve.LIMIT_REASON_PREFIX},
        ]
        return supervisor_records.Launch("failed", failure={"kind": "quota_exhausted", "excluded": excluded})

    ops.server_start = served
    current = NOW
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(current, "gen-1")
    assert supervisor.state.launch_wait_until == release
    current = release
    supervisor.step(current, "gen-1")
    assert supervisor.state.orchestrator is not None
    assert ops.arguments[-1]["excluded_engines"] == ["codex"], "解けたClaudeは候補へ戻す"


def test_payg_launch_rejected_for_quota_waits_instead_of_counting_a_failure(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda engine, _role: engine == "claude")
    excluded = [
        {"engine": "claude", "reason": candidate_exclusions.LEGACY_CLAUDE_RATE_LIMIT_REASON},
        {"engine": "codex", "reason": codex_reserve.LIMIT_REASON_PREFIX},
    ]
    failure = {"kind": "unavailable", "excluded": excluded}
    ops.server_start = lambda _key, _arguments: supervisor_records.Launch("failed", failure=failure)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.state.rejected_engines = {"claude": NOW + 86400, "codex": NOW + 86400}
    supervisor.step(NOW, "gen-1")
    assert ops.arguments[-1]["payg_only_engines"] == ["claude"]
    assert supervisor.state.launch_wait_until == NOW + sv.USAGE_LIMIT_WAIT_SECONDS
    assert not supervisor.state.failures


def test_guard_release_far_away_is_still_retried_within_the_regular_wait() -> None:
    resets_at = datetime.datetime.fromtimestamp(NOW + 86400, datetime.UTC).isoformat()
    item = {"engine": "claude", "reason": claude_quota_guard.REASON_PREFIX, "resets_at": resets_at}
    launch = supervisor_records.Launch("failed", failure={"kind": "quota_exhausted", "excluded": [item]})
    assert supervisor_records.launch_releases(launch, ["claude"], NOW, 1800) == {"claude": NOW + 1800}


def test_guard_release_is_the_first_moment_the_guard_lets_go() -> None:
    week = claude_quota_guard.WEEK_SECONDS
    window = {"used_percent": 70, "resets_at": NOW + week * 0.39, "duration_seconds": week, "observed_at": NOW}
    released = claude_quota_guard.released_at(window, now=NOW)
    # 経過の割合（61%）が使用率（70%）に並ぶ時刻に解ける。  pyfltr: allow-comment
    assert released == pytest.approx(NOW + week * 0.09, abs=1)
    reached = claude_quota_guard.released_at({**window, "used_percent": 100}, now=NOW)
    assert reached == pytest.approx(window["resets_at"], abs=1)
    assert claude_quota_guard.released_at({**window, "resets_at": None}, now=NOW) is None


@pytest.mark.usefixtures("agents_server_isolation")
def test_finishing_orchestrator_launch_requery_keeps_single_conversation(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ペース保護対象外のオーケストレーター起動で、起動要求を再照会しても会話は1つ。  pyfltr: allow-comment"""
    import time

    from agent_toolkit._atk import usage_refresh
    from agent_toolkit._common import usage_settings

    now = 2_000_000_000
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max"})
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {"kind": "session", "percent": 10.0, "resets_at": now + 3600},
                    {"kind": "weekly_all", "percent": 60.0, "resets_at": now + round(0.70 * 7 * 86400)},
                ]
            }
        },
        contract="max",
    )
    window, prediction = claude_quota_guard.observed(now=now)
    decision = claude_quota_guard.evaluate(prediction, window=window)
    assert claude_quota_guard.blocks_new_work(decision, payg_available=False)

    # ペース保護を外した起動がpendingのまま再照会されても、同じ要求の1会話だけを完了させる。  pyfltr: allow-comment
    created: dict[str, str] = {}
    queries: list[str] = []
    ready = False

    def served(key: str, arguments: Mapping[str, Any]) -> supervisor_records.Launch:
        queries.append(key)
        assert arguments["mode"] == "delegate" and arguments["model_type"] == "orchestrate"
        session_id = created.setdefault(key, f"orch-{len(created) + 1}")
        return supervisor_records.Launch("started", session_id) if ready else supervisor_records.Launch("pending")

    ops.server_start = served
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)

    assert supervisor.step(NOW, "gen-1") == "continue"
    assert supervisor.state.launch_attempt == 0 and supervisor.state.orchestrator is None
    assert supervisor.step(NOW + 30, "gen-1") == "continue"
    assert supervisor.state.launch_attempt == 0 and supervisor.state.orchestrator is None
    assert len(created) == 1

    ready = True
    assert supervisor.step(NOW + 60, "gen-1") == "continue"
    assert supervisor.state.orchestrator == "orch-1"
    assert queries == ["orchestrator:0", "orchestrator:0", "orchestrator:0"]
    assert len(created) == 1


def test_worker_ends_reach_the_orchestrator_after_the_journal_was_swept(tmp_path: pathlib.Path, ops: _Ops) -> None:
    """7日より長く止めた間に待機記録が消え、番号が1へ戻っても、終了と本文を取り違えずに届ける。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    root, state_root = supervisor.supervisor_id, tmp_path / "state"

    def finish(name: str) -> None:
        body = tmp_path / f"{name}.md"
        body.write_text(f"続行できない区分: {name}の報告", encoding="utf-8")
        row = {"session_id": name, "status": "completed", "agent_message_path": str(body)}
        wait_journal.record(root, [([f"end:{name}:1:t"], row)], recipient=root, state_root=state_root)

    ops.journal = lambda: wait_journal.entries(wait_journal.journal_path(root, state_root))  # type: ignore[method-assign]
    for index in range(5):
        finish(f"old-{index}")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 60, "gen-1")
    assert supervisor.state.ingested == 5

    directory = state_root / "agents-server" / root
    week_ago = time.time() - 8 * 86400
    for path in [*directory.rglob("*"), directory]:
        os.utime(path, (week_ago, week_ago))
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=state_root)
    assert not directory.exists()

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    for index in range(3):
        finish(f"new-{index}")
    ops.status[orchestrator] = "completed"
    again.step(NOW + 8 * 86400, "gen-1")
    delivered = ops.sent[-1][1]
    assert all(f"new-{index}の報告" in delivered for index in range(3)) and "old-" not in delivered


def _exhausted(ops: _Ops, monkeypatch: pytest.MonkeyPatch) -> None:
    def journal() -> list[Mapping[str, Any]]:
        raise OSError(errno.EMFILE, "Too many open files")

    def unreadable(_directory: pathlib.Path) -> None:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(ops, "journal", journal)
    monkeypatch.setattr(supervisor_records.state_file, "read_strict", unreadable)


def test_an_unreadable_state_is_kept_and_read_again(tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.state.kept.append({"id": "msg-1", "text": "続けて守る指示", "at": NOW})
    supervisor.record_service_scope("scope")
    path = tmp_path / "supervisor" / "state.json"
    before = path.read_text(encoding="utf-8")
    with monkeypatch.context() as patched:
        _exhausted(ops, patched)
        assert supervisor.step(NOW + 60, "gen-1") == "continue"
        assert supervisor.step(NOW + 90, "gen-1") == "continue"
        (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
        assert supervisor.step(NOW + 100, "gen-1") == "stop"
        assert path.read_text(encoding="utf-8") == before
        with pytest.raises(OSError):
            sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW + 120, "gen-1")
    assert supervisor.supervisor_id == json.loads(before)["supervisor_id"]
    assert supervisor.state.orchestrator == orchestrator and len(supervisor.state.kept) == 1
    assert ops.launches == ["orchestrator:0"]


@pytest.mark.parametrize("content", ["{", "[]", "{}"])
def test_a_broken_state_is_set_aside_before_starting_over(
    tmp_path: pathlib.Path, ops: _Ops, content: str, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "supervisor"
    directory.mkdir()
    (directory / "state.json").write_text(content, encoding="utf-8")
    sv.Supervisor(directory, ops)
    (kept,) = directory.glob("state.broken-*.json")
    assert kept.read_text(encoding="utf-8") == content and str(kept) in capsys.readouterr().err
    assert json.loads((directory / "state.json").read_text(encoding="utf-8"))["supervisor_id"]
