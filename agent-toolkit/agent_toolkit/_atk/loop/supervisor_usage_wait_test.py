from __future__ import annotations

import dataclasses
import datetime
import itertools
import json
import pathlib

import pytest

from agent_toolkit._atk import candidate_exclusions, config_resolution
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import antigravity_cli, claude_quota_guard, codex_reserve, quota_failure
from agent_toolkit._testing.launch_stops_support import Admission

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _waiting(resets: float | None) -> quota_failure.Failure:
    error: dict[str, object] = {"type": "usage_limit", "limit_type": "five_hour", "elapsed_seconds": 60}
    if resets is not None:
        error["resets_at"] = datetime.datetime.fromtimestamp(resets, datetime.UTC).isoformat()
    failure = supervisor_records.quota({"status": "running", "engine": "claude", "api_error": error})
    assert failure is not None
    return failure


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


def test_running_orchestrator_past_the_reset_is_replaced(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    resets = NOW + 10 + 899
    ops.quota[orchestrator] = _waiting(resets)
    for at in (NOW + 10, resets - 1, resets + sv.USAGE_LIMIT_RESUME_GRACE_SECONDS - 1):
        assert supervisor.step(at, "gen-1") == "continue"
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped, "解除予定と猶予の前は待つ"
    assert not ops.rejected() and not supervisor.state.failures

    assert supervisor.step(resets + sv.USAGE_LIMIT_RESUME_GRACE_SECONDS, "gen-1") == "continue"
    successor = supervisor.state.orchestrator
    assert successor == orchestrator and supervisor.state.generation == 2 and not ops.stopped
    assert supervisor.state.orchestrators[-1]["reason"] == "利用上限の解除予定を過ぎても再開しない"
    assert "excluded_engines" not in ops.arguments[-1], "解除後の上限では候補を変えない"
    assert not supervisor.state.failures, "利用上限の待ちは停止の回数に数えない"


@pytest.mark.parametrize("remaining", [900, 5 * 86400, None])
def test_long_usage_wait_hands_off_to_another_engine(tmp_path: pathlib.Path, ops: FakeOps, remaining: int | None) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    now = NOW + 10
    ops.quota[orchestrator] = _waiting(None if remaining is None else now + remaining)
    assert supervisor.step(now, "gen-1") == "continue"
    assert supervisor.state.generation == 2
    assert supervisor.state.generation == 2 and not ops.stopped
    assert ops.arguments[-1]["excluded_engines"] == ["claude"]
    assert ops.rejected() == {"claude": now + (remaining or sv.USAGE_LIMIT_WAIT_SECONDS)}
    assert not supervisor.state.failures


@pytest.mark.parametrize("engine", ["agy", None])
def test_wait_without_an_engine_wide_limit_keeps_the_conversation(
    tmp_path: pathlib.Path, ops: FakeOps, engine: str | None
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.quota[orchestrator] = dataclasses.replace(_waiting(NOW + 3600), engine=engine)
    assert supervisor.step(NOW + 10, "gen-1") == "continue"
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped
    assert not ops.rejected()


def test_long_wait_keeps_predecessor_until_a_successor_can_start(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    now = NOW + 10
    ops.quota[orchestrator] = _waiting(now + 3600)
    ops.server_start = lambda _key, _arguments: _no_candidates(("codex", "model-a", _LIMITED))
    assert supervisor.step(now, "gen-1") == "continue"
    retry = now + sv.USAGE_LIMIT_WAIT_SECONDS
    assert ops.release() == retry
    starts = len(ops.arguments)
    assert supervisor.step(retry - 1, "gen-1") == "continue"
    assert len(ops.arguments) == starts
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped
    assert not supervisor.state.failures

    ops.server_start = None
    assert supervisor.step(retry, "gen-1") == "continue"
    assert supervisor.state.generation == 2 and ops.arguments[-1]["excluded_engines"] == ["claude"]


@pytest.mark.parametrize("successor", ["none", "codex"])
def test_early_recovery_returns_claude_before_the_reset(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, successor: str
) -> None:
    monkeypatch.setattr(sv.supervisor_payg, "usable", lambda *_args: [])
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    release = now + 4 * 86400
    ops.quota[predecessor] = _waiting(release)
    if successor == "none":
        ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", "呼出元が外した"))
    supervisor.step(now, "gen-1")
    assert ops.rejected() == {"claude": release}
    interval = sv.supervisor_payg.CHECK_SECONDS
    ops.server_start = None
    starts = len(ops.arguments)
    supervisor.step(now + interval, "gen-1")
    supervisor.step(now + interval + 30, "gen-1")
    assert ops.recovery_checks == [("five_hour", now)], "間隔を空けて、拒否より後の観測だけで確かめる"
    assert ops.rejected() == {"claude": release} and len(ops.arguments) == starts

    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    ops.recovered = True
    supervisor.step(now + 2 * interval, "gen-1")
    assert not ops.rejected() and not supervisor.waiting
    if successor == "none":
        assert (
            supervisor.state.generation == 2
            and supervisor.state.orchestrator == predecessor
            and "excluded_engines" not in ops.arguments[-1]
        )
    supervisor.step(now + 4 * interval, "gen-1")
    assert len(ops.recovery_checks) == 2, "回復の後は確かめない"


def _restart_with_state_of_the_previous_version(tmp_path: pathlib.Path, ops: FakeOps) -> sv.Supervisor:
    path = tmp_path / "supervisor" / "state.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    old = {"usage_limit_until": 2 * NOW, "launch_wait_until": 2 * NOW, "rejected_engines": {"codex": 2 * NOW}}
    path.write_text(json.dumps(raw | old), encoding="utf-8")
    return sv.Supervisor(tmp_path / "supervisor", ops)


def _use_candidates(monkeypatch: pytest.MonkeyPatch, candidates: str) -> None:
    monkeypatch.setattr(config_resolution, "stage_model_candidates", lambda *_args, **_options: (candidates, "user"))


@pytest.mark.parametrize("wait", ["handoff", "stopped", "stopped-payg", "guarded", "limited"])
@pytest.mark.parametrize("restarted", [False, True])
def test_every_claude_wait_ends_soon_after_an_early_recovery(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, wait: str, restarted: bool
) -> None:
    _use_candidates(monkeypatch, "claude:opus/medium")
    release = NOW + 4 * 86400
    now = NOW + 10
    if wait in ("guarded", "limited"):
        reason = _GUARDED if wait == "guarded" else candidate_exclusions.LEGACY_CLAUDE_RATE_LIMIT_REASON
        ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", reason))
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    else:
        supervisor, predecessor = _started(tmp_path, ops)
        quota = _waiting(release)
        if wait == "stopped-payg":
            connections = {
                "subscription": quota_failure.Connection("usage_limit", True, "seven_day", quota.resets_at),
                "payg": quota_failure.Connection("api_credits"),
            }
            quota = dataclasses.replace(quota, connections=connections)
        ops.quota[predecessor] = quota
        ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", "呼出元が外した"))
        if wait != "handoff":
            ops.status[predecessor] = "failed"
    supervisor.step(now, "gen-1")
    if restarted:
        supervisor = _restart_with_state_of_the_previous_version(tmp_path, ops)
    starts = len(ops.arguments)
    interval = sv.supervisor_payg.CHECK_SECONDS
    quiet = min(now + 4 * interval, (ops.release() or release) - 1)
    while now + 30 < quiet:
        now += 30
        supervisor.step(now, "gen-1")
    assert len(ops.arguments) == starts, "枠が戻らない間は起動を試さない"
    assert 2 <= len(ops.recovery_checks) <= 4

    ops.server_start = None
    ops.recovered = True
    recovered = now
    while len(ops.arguments) == starts and now < recovered + 86400:
        now += 30
        supervisor.step(now, "gen-1")
    assert now - recovered <= interval + 30
    assert supervisor.state.orchestrator is not None and "excluded_engines" not in ops.arguments[-1]


@pytest.mark.parametrize("sent", [False, True])
@pytest.mark.parametrize("limit_type", ["five_hour", "seven_day_overage_included"])
def test_a_kept_conversation_ends_the_claude_wait_when_claude_is_the_only_candidate(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, limit_type: str, sent: bool
) -> None:
    _use_candidates(monkeypatch, "claude:opus/medium")
    supervisor, _ = _started(tmp_path, ops)
    ops.quota["orch-1"] = dataclasses.replace(_waiting(NOW + 4 * 86400), limit_type=limit_type)
    info = ops.info
    monkeypatch.setattr(
        ops, "info", lambda session: dataclasses.replace(info(session), started_at=str(now) if sent else "一定")
    )
    now = NOW + 10
    observable = limit_type == "five_hour"
    recovered = now + (900 if observable else 0)
    while supervisor.state.generation == 1 and now < NOW + 86400:
        ops.recovered = observable and now >= recovered
        supervisor.step(now, "gen-1")
        now += 30
    assert recovered < now <= recovered + (sv.supervisor_payg.CHECK_SECONDS if observable else sv.USAGE_LIMIT_WAIT_SECONDS) + 60
    assert "excluded_engines" not in ops.arguments[-1] and "claude" not in ops.rejected()


@pytest.mark.parametrize("status", ["running", "failed"])
def test_claude_quota_without_observations_is_retried_before_its_reset(
    tmp_path: pathlib.Path, ops: FakeOps, status: str
) -> None:
    supervisor, predecessor = _started(tmp_path, ops)
    quota = dataclasses.replace(_waiting(NOW + 4 * 86400), waits=False, limit_type="seven_day_overage_included")
    ops.quota[predecessor] = quota
    ops.status[predecessor] = status
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", "呼出元が外した"))
    now = NOW + 10
    supervisor.step(now, "gen-1")
    starts = len(ops.arguments)
    assert ops.rejected()["claude"] == now + sv.USAGE_LIMIT_WAIT_SECONDS

    ops.server_start = None
    while len(ops.arguments) == starts and now < NOW + 86400:
        now += 30
        supervisor.step(now, "gen-1")
    assert now - NOW <= sv.USAGE_LIMIT_WAIT_SECONDS + 60
    assert supervisor.state.generation == 2 and supervisor.state.orchestrator == predecessor
    assert "excluded_engines" not in ops.arguments[-1]


def test_a_new_claude_wait_ignores_observations_before_its_rejection(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", _GUARDED))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    again = ops.release()
    assert again is not None
    supervisor.step(again, "gen-1")
    assert len(ops.arguments) == 2
    supervisor.step(again + 30, "gen-1")
    before = len(ops.recovery_checks)
    supervisor.step(again + sv.supervisor_payg.CHECK_SECONDS, "gen-1")
    assert ops.recovery_checks[before:] == [(None, again)]
    assert all(since >= again for _, since in ops.recovery_checks), "拒否より前の観測を回復の根拠にしない"


def test_early_recovery_ends_the_wait_of_a_stopped_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    ops.status[predecessor] = "failed"
    ops.quota[predecessor] = _waiting(now + 4 * 86400)
    supervisor.step(now, "gen-1")
    assert ops.waits_until() == now + 4 * 86400
    ops.recovered = True
    supervisor.step(now + sv.supervisor_payg.CHECK_SECONDS, "gen-1")
    assert supervisor.state.generation == 2 and supervisor.state.orchestrator == predecessor and ops.waits_until() is None


def test_a_long_wait_replaces_the_conversation_after_its_message_is_accepted(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = ["reserved"]
    supervisor.step(NOW + 10, "gen-1")
    ops.status[orchestrator] = "running"
    ops.quota[orchestrator] = _waiting(NOW + 3600)
    supervisor.step(NOW + 40, "gen-1")
    assert supervisor.state.pending_handoff is None and not ops.stopped
    ops.settle(supervisor_records.Delivery.ACCEPTED)
    supervisor.step(NOW + 70, "gen-1")
    assert supervisor.state.generation == 2 and not ops.stopped


def test_running_without_usage_wait_is_not_read_as_quota() -> None:
    assert supervisor_records.quota({"status": "running", "api_error": {"type": "overload"}}) is None
    assert supervisor_records.quota({"status": "running"}) is None
    failed = {"status": "failed", "api_error": {"type": "usage_limit", "resets_at": "2026-12-09T00:30:00+00:00"}}
    assert supervisor_records.quota(failed) is None, "解除待ちの欄は実行中の会話に限って読む"


_UNLISTED = "Codex App Serverのmodel/listに利用可能な系列がありません"
_LIMITED = codex_reserve.LIMIT_REASON_PREFIX + "（観測した窓=codex:primary）"
_GUARDED = claude_quota_guard.REASON_PREFIX + "（見込み95%）"


def _no_candidates(*items: tuple[str, str, str]) -> supervisor_records.Launch:
    excluded = [{"engine": engine, "model": model, "effort": "medium", "reason": reason} for engine, model, reason in items]
    return supervisor_records.Launch(
        "failed", detail="no model candidates remain", failure={"kind": "no_candidates", "excluded": excluded}
    )


def test_wait_retries_when_another_stage_candidate_returns(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = "codex:gpt-6.3-astra"
    original = "claude:opus"
    current = original
    intervals = sv.supervisor_payg.CHECK_SECONDS

    def stage_candidates(stage: str, *, filtered: list[str] | None = None) -> tuple[str, str]:
        assert stage == "orchestrate"
        if filtered is not None and current == original:
            filtered.append(candidate)
        return current, "user"

    monkeypatch.setattr(config_resolution, "stage_model_candidates", stage_candidates)
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    release = now + 3600
    ops.quota[predecessor] = _waiting(release)
    starts = len(ops.arguments)
    assert supervisor.step(now, "gen-1") == "continue"
    assert ops.rejected() == {"claude": release}
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(now + intervals, "gen-1") == "continue"
    assert len(ops.arguments) == starts and supervisor.state.pending_handoff is None, "会話を替えずに、前任の再開を待つ"
    assert supervisor.state.exhaustion[-1]["causes"] == ["claude: 利用上限"]
    current += "," + candidate
    assert supervisor.step(now + 2 * intervals, "gen-1") == "continue"
    assert len(ops.arguments) == starts + 1 and ops.arguments[-1]["excluded_engines"] == ["claude"]
    assert supervisor.state.orchestrator == predecessor and supervisor.state.generation == 2
    assert ops.rejected() == {"claude": release}
    assert not supervisor.waiting


def test_a_refused_launch_is_not_repeated_until_the_candidate_changes(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    interval = sv.supervisor_payg.CHECK_SECONDS
    _use_candidates(monkeypatch, "claude:opus,codex:model-a")
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    ops.quota[predecessor] = _waiting(now + 3600)
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", "呼出元が外した"))
    assert supervisor.step(now, "gen-1") == "continue"
    assert supervisor.waiting
    starts = len(ops.arguments)
    assert supervisor.step(now + interval, "gen-1") == "continue"
    assert len(ops.arguments) == starts

    _use_candidates(monkeypatch, "claude:opus,codex:model-b")
    assert supervisor.step(now + 2 * interval, "gen-1") == "continue"
    assert len(ops.arguments) == starts + 1
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(now + 3 * interval, "gen-1") == "continue"
    assert len(ops.arguments) == starts + 1, "起動し直しても、断られた候補をすぐに試さない"
    assert supervisor.step(now + 2 * interval + sv.USAGE_LIMIT_WAIT_SECONDS, "gen-1") == "continue"
    assert len(ops.arguments) == starts + 2


@pytest.mark.parametrize("broken", ["read", "write"])
def test_a_broken_stop_table_neither_stops_nor_repeats_launches(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    def fail(*_arguments: object) -> list[object]:
        raise OSError("利用枠のDBを読めない")

    if broken == "read":
        monkeypatch.setattr(ops, "admissions", fail)
    else:
        monkeypatch.setattr(ops, "record_connection", lambda _stop: None)
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", _GUARDED), ("codex", "astra", _LIMITED))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    for offset in (0, 30, sv.USAGE_LIMIT_WAIT_SECONDS - 1):
        supervisor.step(NOW + offset, "gen-1")
    assert len(ops.arguments) == 1
    ops.server_start = None
    supervisor.step(NOW + sv.USAGE_LIMIT_WAIT_SECONDS, "gen-1")
    assert supervisor.state.orchestrator is not None


def test_codex_usage_is_read_again_while_it_blocks_the_launch(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", _GUARDED), ("codex", "astra", _LIMITED))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    for offset in range(0, 1200, 30):
        supervisor.step(NOW + offset, "gen-1")
    assert ops.codex_refreshes == 1200 // sv.supervisor_payg.CHECK_SECONDS


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        (
            [
                ("codex", "model-a", _LIMITED),
                ("codex", "model-b", _UNLISTED),
            ],
            (True, {"codex"}),
        ),
        ([("claude", "test", _GUARDED), ("codex", "model-a", _LIMITED)], (True, {"claude", "codex"})),
        (
            [("claude", "test", _GUARDED), ("codex", "model-b", _UNLISTED)],
            (False, {"claude"}),
        ),
        ([("codex", "model-b", _UNLISTED)], (False, set())),
    ],
)
def test_no_candidates_is_a_quota_wait_when_every_engine_is_limited(
    items: list[tuple[str, str, str]], expected: tuple[bool, set[str]]
) -> None:
    assert supervisor_records.launch_quota(_no_candidates(*items), ()) == expected


def test_caller_excluded_engine_does_not_hide_another_engines_ordinary_failure() -> None:
    caller = ("claude", "test", "呼出元が外した")
    assert supervisor_records.launch_quota(_no_candidates(caller), ("claude",)) == (True, set())
    mixed = _no_candidates(caller, ("codex", "model-b", _UNLISTED))
    assert supervisor_records.launch_quota(mixed, ("claude",)) == (False, set())


def test_quota_exhausted_uses_observed_engines_without_reclassifying_the_failure() -> None:
    launch = supervisor_records.Launch(
        "failed",
        failure={
            "kind": "quota_exhausted",
            "excluded": [None, {"engine": 32}, {"engine": "claude"}, {"engine": "codex", "reason": "詳細なし"}],
        },
    )
    assert supervisor_records.launch_quota(launch, ("claude",)) == (True, {"codex"})
    assert supervisor_records.launch_releases(launch, ["codex"], NOW, 600) == {"codex": NOW + 600}


def test_quota_only_resolution_failure_neither_counts_nor_notifies(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "test", _GUARDED), ("codex", "model-a", _LIMITED))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    at = NOW
    for _ in range(sv.FAILURE_LIMIT + 2):
        assert supervisor.step(at, "gen-1") == "continue"
        at += sv.USAGE_LIMIT_WAIT_SECONDS
    assert not supervisor.state.failures and not ops.notified
    assert set(ops.rejected()) == {"claude", "codex"}
    history = supervisor_records.load(tmp_path / "supervisor").exhaustion
    assert len(history) == 1 and history[0]["at"] == NOW
    assert {cause.split(":")[0] for cause in history[0]["causes"]} == {"codex", "claude"}
    ops.server_start = None
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(at, "gen-1")
    assert supervisor_records.load(tmp_path / "supervisor").exhaustion[-1] == {"at": at, "causes": []}


_AGY_FAILED = "agy CLI failed"


def _unavailable(*items: tuple[str, str, str]) -> supervisor_records.Launch:
    launch = _no_candidates(*items)
    assert launch.failure is not None
    return supervisor_records.Launch(launch.state, detail=launch.detail, failure={**launch.failure, "kind": "unavailable"})


def test_unavailable_with_only_quota_reasons_is_a_quota_wait() -> None:
    launch = _unavailable(("claude", "test", _GUARDED), ("codex", "model-a", _LIMITED))
    assert supervisor_records.launch_quota(launch, ()) == (True, {"claude", "codex"})


def test_agy_quota_with_other_engines_limited_is_a_quota_wait() -> None:
    agy = antigravity_cli.describe_quota("Third-party quota reached. Resets in 150h1m59s.", None)
    launch = _unavailable(("agy", "model-c", agy), ("claude", "test", _GUARDED), ("codex", "model-a", _LIMITED))
    assert supervisor_records.launch_quota(launch, ()) == (True, {"agy", "claude", "codex"})
    assert supervisor_records.launch_failure_reason(launch) == launch.state


def test_persistent_non_quota_launch_failure_notifies_once_with_the_reason(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    launch = _unavailable(("agy", "model-c", _AGY_FAILED), ("claude", "test", _GUARDED), ("codex", "model-a", _LIMITED))
    assert supervisor_records.launch_failure_reason(launch) == "agy: agy CLI failed"
    ops.server_start = lambda _key, _arguments: launch
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    at = NOW
    end = NOW + supervisor_records.FAILURE_NOTICE_SECONDS + sv.FAILURE_PAUSE_SECONDS * 3
    while at <= end:
        assert supervisor.step(at, "gen-1") == "continue"
        at += 60
    assert len(ops.notified) == 1, ops.notified
    assert "オーケストレーターの起動" in ops.notified[0] and "agy: agy CLI failed" in ops.notified[0]
    assert "休んで" not in ops.notified[0]


def test_unavailable_with_a_real_failure_in_a_limited_engine_is_not_a_quota_wait() -> None:
    launch = _unavailable(("claude", "test-a", _GUARDED), ("claude", "test-b", "認証の期限が過ぎた"))
    assert supervisor_records.launch_quota(launch, ()) == (False, {"claude"})


def test_launch_failure_reason_ignores_caller_excluded_engines_and_digits() -> None:
    first = _unavailable(("agy", "m", "失敗 pid=123"), ("claude", "test", "呼出元が外した"))
    second = _unavailable(("agy", "m", "失敗 pid=456"))
    assert supervisor_records.launch_failure_reason(first, ("claude",)) == supervisor_records.launch_failure_reason(second)


def test_orchestrator_that_keeps_stopping_notifies_once(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _orchestrator = _started(tmp_path, ops)
    at = NOW + 10
    for _ in range(sv.FAILURE_LIMIT * 4):
        current = supervisor.state.orchestrator
        if current is not None:
            ops.status[current] = "failed"
        assert supervisor.step(at, "gen-1") == "continue"
        at += sv.FAILURE_PAUSE_SECONDS // 2
    assert len(ops.notified) == 1, ops.notified
    assert "休んで" not in ops.notified[0]


def test_orchestrator_that_stops_slowly_across_pauses_notifies_once(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _orchestrator = _started(tmp_path, ops)
    at = NOW
    for _ in range(sv.FAILURE_LIMIT * 6):
        at += 25 * 60
        current = supervisor.state.orchestrator
        if current is not None:
            ops.status[current] = "failed"
        assert supervisor.step(at, "gen-1") == "continue"
    assert len(ops.notified) == 1, ops.notified
    assert "オーケストレーター" in ops.notified[0] and "起動しても止まる" in ops.notified[0]


def test_agy_quota_at_launch_keeps_other_agy_models(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    agy = antigravity_cli.describe_quota("Third-party quota reached. Resets in 150h1m59s.", None)
    launch = _unavailable(("agy", "model-c", agy), ("claude", "test", _GUARDED), ("codex", "model-a", _LIMITED))
    ops.server_start = lambda _key, _arguments: launch
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(NOW, "gen-1") == "continue"
    assert set(ops.rejected()) == {"claude", "codex"}
    assert not supervisor.state.failures and not ops.notified


def test_agy_quota_after_start_hands_off_without_waiting_or_excluding_agy(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    resets = datetime.datetime.fromtimestamp(NOW + 6 * 86400, datetime.UTC).isoformat()
    quota = quota_failure.classify(
        {"engine": "agy", "message": "Third-party quota reached.", "usageLimit": {"resetsAt": resets}}
    )
    assert quota is not None
    ops.status[orchestrator] = "failed"
    ops.quota[orchestrator] = dataclasses.replace(quota, engine="agy")
    assert supervisor.step(NOW + 10, "gen-1") == "continue"
    assert "agy" not in ops.rejected()
    assert ops.waits_until() is None, "agyの他のモデルが使えるため、解除まで待たない"
    assert supervisor.state.generation == 2, "後任を起動する"
    assert not supervisor.state.failures


def _with_resets(launch: supervisor_records.Launch, resets: dict[str, float]) -> supervisor_records.Launch:
    assert launch.failure is not None
    excluded = [
        {**item, "resets_at": datetime.datetime.fromtimestamp(resets[item["model"]], datetime.UTC).isoformat()}
        if item["model"] in resets
        else item
        for item in launch.failure["excluded"]
    ]
    return dataclasses.replace(launch, failure={**launch.failure, "excluded": excluded})


def test_launch_waits_until_the_earliest_reset_when_every_limited_candidate_has_one(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_candidates(monkeypatch, "agy:model-c/medium,codex:model-a/medium")
    agy = antigravity_cli.describe_quota("観測残量0%", None)
    earliest = NOW + 7 * 3600
    launch = _with_resets(
        _unavailable(("agy", "model-c", agy), ("codex", "model-a", _LIMITED)),
        {"model-c": NOW + 6 * 86400, "model-a": earliest},
    )
    ops.server_start = lambda _key, _arguments: launch
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(NOW, "gen-1") == "continue"
    assert ops.release() == earliest
    starts = len(ops.arguments)
    assert supervisor.step(NOW + sv.USAGE_LIMIT_WAIT_SECONDS, "gen-1") == "continue"
    assert len(ops.arguments) == starts, "最も早い解除の前は起動を試さない"
    assert not supervisor.state.failures and not ops.notified


def test_launch_keeps_the_regular_retry_when_a_limited_candidate_has_no_reset(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    agy = antigravity_cli.describe_quota("観測残量0%", None)
    launch = _with_resets(_unavailable(("agy", "model-c", agy), ("claude", "test", _GUARDED)), {"model-c": NOW + 6 * 86400})
    ops.server_start = lambda _key, _arguments: launch
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(NOW, "gen-1") == "continue"
    assert ops.release() == NOW + sv.USAGE_LIMIT_WAIT_SECONDS


def test_launch_refused_by_a_model_quota_waits_for_that_quota(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    kind = "seven_day_overage_included"
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", f"429:{kind}"))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    for now in range(int(NOW), int(NOW) + 3 * 3600, 30):
        supervisor.step(now, "gen-1")
    assert len(ops.arguments) == 3 * 3600 // sv.USAGE_LIMIT_WAIT_SECONDS
    assert {checked for checked, _ in ops.recovery_checks} == {kind, None}


@pytest.mark.parametrize("resumed", [False, True])
def test_a_predecessor_that_resumes_before_the_handoff_starts_keeps_its_turn(
    tmp_path: pathlib.Path, ops: FakeOps, resumed: bool
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.quota[orchestrator] = _waiting(NOW + 3600)
    ops.connections[orchestrator] = ("claude", "subscription")
    ops.server_start = lambda _key, _arguments: supervisor_records.Launch("failed", detail="一時的な失敗")
    supervisor.step(NOW + 10, "gen-1")
    assert supervisor.state.pending_handoff is not None
    if resumed:
        del ops.quota[orchestrator]
    ops.server_start = None
    supervisor.step(NOW + 40, "gen-1")
    assert supervisor.state.pending_handoff is None and supervisor.state.generation == (1 if resumed else 2)
    assert bool(ops.rejected()) is not resumed


@pytest.mark.parametrize("wait", ["kept-conversation", "suspended-handoff", "suspended-while-running"])
def test_codex_reserve_block_ends_after_an_early_reset_without_ending_the_conversation(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, wait: str
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    now = NOW + 10
    reset_at = now + 1200
    observed = {"blocked": True}
    admissions = ops.admissions

    def judged(at: float) -> list[Admission]:
        reason = codex_reserve.REASON_PREFIX if observed["blocked"] else None
        return [
            dataclasses.replace(item, reason=item.reason or reason) if item.candidate[0] == "codex" else item
            for item in admissions(at)
        ]

    checks: list[float] = []

    def refresh() -> None:
        checks.append(now)
        observed["blocked"] = now < reset_at

    monkeypatch.setattr(ops, "admissions", judged)
    monkeypatch.setattr(ops, "refresh_codex", refresh)
    if wait == "kept-conversation":
        ops.quota[orchestrator] = _waiting(NOW + 4 * 86400)
    else:
        ops.reject("claude", NOW + 4 * 86400, at=NOW)
        ops.status[orchestrator] = "completed"
        (tmp_path / "supervisor" / "handoff.json").write_text(json.dumps({"session_id": orchestrator}), encoding="utf-8")
    while supervisor.state.generation == 1 and now < reset_at + 3600:
        supervisor.step(now, "gen-1")
        if wait == "suspended-while-running":
            ops.status[orchestrator] = "running" if now < reset_at + 600 else "completed"
        now += 30
    assert supervisor.state.generation == 2
    assert now - 30 <= reset_at + (600 if wait == "suspended-while-running" else 0) + sv.supervisor_payg.CHECK_SECONDS + 60
    intervals = {later - earlier for earlier, later in itertools.pairwise(checks)}
    assert intervals == {float(sv.supervisor_payg.CHECK_SECONDS)}, "待つ間は同じ間隔で取り直す"
    ended = len(checks)
    for _ in range(40):
        supervisor.step(now, "gen-1")
        now += 30
    assert len(checks) == ended, "起動した後は取り直さない"


def test_codex_is_not_read_again_after_the_kept_conversation_resumes(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.reject("codex", NOW + 4 * 86400, at=NOW)
    ops.quota[orchestrator] = _waiting(NOW + 3600)
    for offset in range(10, 610, 30):
        supervisor.step(NOW + offset, "gen-1")
    refreshed = ops.codex_refreshes
    assert refreshed == 2 and supervisor.state.generation == 1
    del ops.quota[orchestrator]
    for offset in range(610, 1810, 30):
        supervisor.step(NOW + offset, "gen-1")
    assert ops.codex_refreshes - refreshed <= 1, "再開を見た点検の後は取り直さない"
