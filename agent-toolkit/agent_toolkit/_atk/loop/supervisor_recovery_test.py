"""外部の操作が失敗する間もスーパーバイザーが終わらず、停止要求に従い、起動直後の終了を取りこぼさない振る舞い。

組み合わせの網羅は`supervisor_interleaving_test`が確かめる。  pyfltr: allow-comment
"""

from __future__ import annotations

import datetime
import pathlib
from collections.abc import Callable, Mapping
from typing import Any

import pytest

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

    def start(self, key: str, arguments: Mapping[str, Any]) -> supervisor_records.Launch:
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

    def broken() -> list[tuple[str, str, list[str]]]:
        raise KeyError("壊れた記録")

    with monkeypatch.context() as patch:
        patch.setattr(ops, "integration_queue", broken)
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
    window = {"used_percent": 61, "resets_at": NOW + week * 0.39, "duration_seconds": week, "observed_at": NOW}
    released = claude_quota_guard.released_at(window, threshold=95, now=NOW)
    assert released is not None and NOW < released < window["resets_at"]
    reached = claude_quota_guard.released_at({**window, "used_percent": 100}, threshold=95, now=NOW)
    assert reached == pytest.approx(window["resets_at"], abs=1)
    assert claude_quota_guard.released_at({**window, "resets_at": None}, threshold=95, now=NOW) is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")
async def test_pace_exempt_orchestrator_launch_requery_keeps_single_conversation(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ペース保護の対象外にした統括起動で、処理中の起動要求を再照会しても会話が1つのままである。  pyfltr: allow-comment"""
    import asyncio
    import time

    from mcp.types import CallToolRequestParams, CallToolResult, TextContent

    from agent_toolkit._agents_server import mcp_tools, service_start_requests, session_errors
    from agent_toolkit._atk import config as atk_config
    from agent_toolkit._atk import usage_refresh
    from agent_toolkit._atk.loop import launches
    from agent_toolkit._common import usage_settings
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    now = 2_000_000_000
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: True)
    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "opus[1m]", "medium")]
    )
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

    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    (tmp_path / "supervisor" / sv.WORK_DIRECTORY).mkdir(parents=True, exist_ok=True)
    requests = service_start_requests.StartRequests(tmp_path / "start-requests", "supervisor-test")
    entered = asyncio.Event()
    release = asyncio.Event()

    async with _manager_with_fake("claude") as (manager, claude_backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        orig_start = claude_backend.start
        start_attempts = 0

        async def _slow_start(*args: Any, **kwargs: Any) -> Any:
            nonlocal start_attempts
            start_attempts += 1
            entered.set()
            await release.wait()
            return await orig_start(*args, **kwargs)

        claude_backend.start = _slow_start  # type: ignore[method-assign]

        async def _dispatch_start(request: CallToolRequestParams) -> CallToolResult:
            started = await mcp_tools.start(**(request.arguments or {}))
            return CallToolResult(
                content=[TextContent(type="text", text="started")],
                is_error=False,
                structured_content=started,
            )

        async def _query(key: str, arguments: Mapping[str, Any]) -> supervisor_records.Launch:
            rid = launches.request_id("supervisor-1", key)
            status_result = await requests.call(
                "supervisor-1", CallToolRequestParams(name="start_status", arguments={"request_id": rid}), _dispatch_start
            )
            payload = status_result.structured_content or {}
            if payload.get("request_status") == "not_found":
                await requests.call(
                    "supervisor-1",
                    CallToolRequestParams(name="start_submit", arguments={"request_id": rid, "arguments": dict(arguments)}),
                    _dispatch_start,
                )
                status_result = await requests.call(
                    "supervisor-1", CallToolRequestParams(name="start_status", arguments={"request_id": rid}), _dispatch_start
                )
                payload = status_result.structured_content or {}
            parsed = launches._parse(rid, payload)  # noqa: SLF001  # pylint: disable=protected-access
            return supervisor_records.Launch(parsed.state, parsed.session_id, parsed.detail, parsed.failure)

        # 通常委譲は同じ観測でペース保護により止まる。  pyfltr: allow-comment
        with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
            await manager.start("execute", "作業", str(tmp_path))

        # 1回目の起動受付: pending を返し、バックグラウンドで1件だけ起動が進む。  pyfltr: allow-comment
        first_args = supervisor._arguments()  # noqa: SLF001  # pylint: disable=protected-access
        first = await _query("orchestrator:0", first_args)
        assert first.state == "pending"
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        ops.server_start = lambda _k, _a: first
        assert supervisor.step(NOW, "gen-1") == "continue"
        assert supervisor.state.launch_attempt == 0 and supervisor.state.orchestrator is None

        # 2回目の点検: 同じ要求を再照会しても pending のままで、会話は増えない。  pyfltr: allow-comment
        second = await _query("orchestrator:0", first_args)
        assert second.state == "pending"
        ops.server_start = lambda _k, _a: second
        assert supervisor.step(NOW + 30, "gen-1") == "continue"
        assert supervisor.state.launch_attempt == 0 and start_attempts == 1

        # 起動完了後の3回目の点検: 同じ要求から1件目の会話を受け取る。  pyfltr: allow-comment
        release.set()
        await asyncio.gather(*list(requests.tasks))
        third = await _query("orchestrator:0", first_args)
        assert third.state == "started" and third.session_id is not None
        ops.server_start = lambda _k, _a: third
        assert supervisor.step(NOW + 60, "gen-1") == "continue"
        assert supervisor.state.orchestrator == third.session_id
        assert start_attempts == 1
        assert len(claude_backend.start_calls) == 1
        assert len(manager.sessions) == 1
        await requests.close()
