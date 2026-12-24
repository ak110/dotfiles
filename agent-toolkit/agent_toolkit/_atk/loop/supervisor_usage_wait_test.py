"""`running`のまま利用上限の解除を待つオーケストレーターを交代させる振る舞い。  pyfltr: allow-comment

外部（agents_server）は`supervisor_test`の偽物で置き換え、照会の判定は`atk agents show`の形から作る。
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib

import pytest

from agent_toolkit._atk import candidate_exclusions, config_resolution
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import antigravity_cli, claude_quota_guard, codex_reserve, quota_failure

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
    """2026-12-09、agents_serverが解除待ちを再開せず、誰もオーケストレーターを起こさなかった。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    resets = NOW + 10 + 899
    ops.quota[orchestrator] = _waiting(resets)
    for at in (NOW + 10, resets - 1, resets + sv.USAGE_LIMIT_RESUME_GRACE_SECONDS - 1):
        assert supervisor.step(at, "gen-1") == "continue"
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped, "解除予定と猶予の前は待つ"
    assert not supervisor.state.rejected_engines and not supervisor.state.failures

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
    assert supervisor.state.rejected_engines == {"claude": now + (remaining or sv.USAGE_LIMIT_WAIT_SECONDS)}
    assert not supervisor.state.failures


@pytest.mark.parametrize("engine", ["agy", None])
def test_wait_without_an_engine_wide_limit_keeps_the_conversation(
    tmp_path: pathlib.Path, ops: FakeOps, engine: str | None
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.quota[orchestrator] = dataclasses.replace(_waiting(NOW + 3600), engine=engine)
    assert supervisor.step(NOW + 10, "gen-1") == "continue"
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped
    assert not supervisor.state.rejected_engines


def test_long_wait_keeps_predecessor_until_a_successor_can_start(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    now = NOW + 10
    ops.quota[orchestrator] = _waiting(now + 3600)
    ops.server_start = lambda _key, _arguments: _no_candidates(("codex", "model-a", _LIMITED))
    assert supervisor.step(now, "gen-1") == "continue"
    retry = now + sv.USAGE_LIMIT_WAIT_SECONDS
    assert supervisor.state.launch_wait_until == retry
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
    """2026-12-24、週の解除まで数日残してリセット権を使うと、枠が戻っても巡回が止まり続ける形だった。  pyfltr: allow-comment"""
    monkeypatch.setattr(sv.supervisor_payg, "usable", lambda *_args: [])
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    release = now + 4 * 86400
    ops.quota[predecessor] = _waiting(release)
    if successor == "none":
        ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", "呼出元が外した"))
    supervisor.step(now, "gen-1")
    assert supervisor.state.rejected_engines == {"claude": release}
    interval = sv.supervisor_payg.CHECK_SECONDS
    ops.server_start = None
    starts = len(ops.arguments)
    supervisor.step(now + interval, "gen-1")
    supervisor.step(now + interval + 30, "gen-1")
    assert ops.recovery_checks == [("five_hour", now)], "間隔を空けて、拒否より後の観測だけで確かめる"
    assert supervisor.state.rejected_engines == {"claude": release} and len(ops.arguments) == starts

    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    ops.recovered = True
    supervisor.step(now + 2 * interval, "gen-1")
    assert not supervisor.state.rejected_engines and supervisor.state.launch_wait_until is None
    if successor == "none":
        assert (
            supervisor.state.generation == 2
            and supervisor.state.orchestrator == predecessor
            and "excluded_engines" not in ops.arguments[-1]
        )
    supervisor.step(now + 4 * interval, "gen-1")
    assert len(ops.recovery_checks) == 2, "回復の後は確かめない"


def _restart_with_state_of_the_previous_version(tmp_path: pathlib.Path, ops: FakeOps) -> sv.Supervisor:
    """回復の確認の起点を書かない版が保存した状態を読み、起動し直す。  pyfltr: allow-comment"""
    path = tmp_path / "supervisor" / "state.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    del raw["claude_rejection"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    return sv.Supervisor(tmp_path / "supervisor", ops)


@pytest.mark.parametrize("wait", ["handoff", "stopped", "stopped-payg", "guarded", "limited"])
@pytest.mark.parametrize("restarted", [False, True])
def test_every_claude_wait_ends_soon_after_an_early_recovery(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, wait: str, restarted: bool
) -> None:
    """2026-12-24、確認の起点の記録がない待ちでは、枠が戻っても元の期限まで回復を1度も確かめなかった。  pyfltr: allow-comment"""
    monkeypatch.setattr(sv.supervisor_payg, "usable", lambda *_args: [])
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
    quiet = min(now + 4 * interval, (supervisor.state.launch_wait_until or release) - 1)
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


@pytest.mark.parametrize("limit_type", ["five_hour", "seven_day_overage_included"])
def test_a_kept_conversation_ends_the_claude_wait_when_claude_is_the_only_candidate(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, limit_type: str
) -> None:
    """替える先がなく会話を残す間も、点検のたびに同じ拒否を新しい拒否として扱わない。  pyfltr: allow-comment"""
    monkeypatch.setattr(sv.supervisor_payg, "usable", lambda *_args: [])
    supervisor, _ = _started(tmp_path, ops)
    monkeypatch.setattr(
        supervisor,
        "_stage_candidates",
        lambda at, *_args: [] if supervisor.state.rejected_engines.get("claude", 0.0) > at else ["claude:opus/medium"],
    )
    ops.quota["orch-1"] = dataclasses.replace(_waiting(NOW + 4 * 86400), limit_type=limit_type)
    now = NOW + 10
    observable = limit_type == "five_hour"
    recovered = now + (900 if observable else 0)
    while supervisor.state.generation == 1 and now < NOW + 86400:
        ops.recovered = observable and now >= recovered
        supervisor.step(now, "gen-1")
        now += 30
    assert recovered < now <= recovered + (sv.supervisor_payg.CHECK_SECONDS if observable else sv.USAGE_LIMIT_WAIT_SECONDS) + 60
    assert "excluded_engines" not in ops.arguments[-1] and "claude" not in supervisor.state.rejected_engines


@pytest.mark.parametrize("status", ["running", "failed"])
def test_claude_quota_without_observations_is_retried_before_its_reset(
    tmp_path: pathlib.Path, ops: FakeOps, status: str
) -> None:
    """回復を観測できない種類の枠では、解除予定が数日先でも、起動を断られた時と同じ間隔で試し直す。  pyfltr: allow-comment"""
    supervisor, predecessor = _started(tmp_path, ops)
    quota = dataclasses.replace(_waiting(NOW + 4 * 86400), waits=False, limit_type="seven_day_overage_included")
    ops.quota[predecessor] = quota
    ops.status[predecessor] = status
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", "呼出元が外した"))
    now = NOW + 10
    supervisor.step(now, "gen-1")
    starts = len(ops.arguments)
    assert supervisor.state.rejected_engines["claude"] == now + sv.USAGE_LIMIT_WAIT_SECONDS

    ops.server_start = None
    while len(ops.arguments) == starts and now < NOW + 86400:
        now += 30
        supervisor.step(now, "gen-1")
    assert now - NOW <= sv.USAGE_LIMIT_WAIT_SECONDS + 60
    assert supervisor.state.generation == 2 and supervisor.state.orchestrator == predecessor
    assert "excluded_engines" not in ops.arguments[-1]


def test_a_new_claude_wait_ignores_observations_before_its_rejection(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """期限が切れて起動を試し、また断られたら、2度目の拒否より後の観測だけで回復を確かめる。  pyfltr: allow-comment"""
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", _GUARDED))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    again = supervisor.state.launch_wait_until
    assert again is not None
    supervisor.step(again, "gen-1")
    assert len(ops.arguments) == 2
    supervisor.step(again + 30, "gen-1")
    assert not ops.recovery_checks
    supervisor.step(again + sv.supervisor_payg.CHECK_SECONDS, "gen-1")
    assert ops.recovery_checks == [(None, again)]


def test_early_recovery_ends_the_wait_of_a_stopped_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    ops.status[predecessor] = "failed"
    ops.quota[predecessor] = _waiting(now + 4 * 86400)
    supervisor.step(now, "gen-1")
    assert supervisor.state.usage_limit_until == now + 4 * 86400
    ops.recovered = True
    supervisor.step(now + sv.supervisor_payg.CHECK_SECONDS, "gen-1")
    assert (
        supervisor.state.generation == 2
        and supervisor.state.orchestrator == predecessor
        and supervisor.state.usage_limit_until is None
    )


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
    monkeypatch.setattr(sv.supervisor_payg, "usable", lambda *_args: [])
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    release = now + 3600
    ops.quota[predecessor] = _waiting(release)
    starts = len(ops.arguments)
    assert supervisor.step(now, "gen-1") == "continue"
    assert supervisor.state.rejected_engines == {"claude": release}
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(now + intervals, "gen-1") == "continue"
    assert len(ops.arguments) == starts and supervisor.state.pending_handoff is None, "会話を替えずに、前任の再開を待つ"
    assert supervisor.state.exhaustion[-1]["causes"] == ["claude: 利用上限"]
    current += "," + candidate
    assert supervisor.step(now + 2 * intervals, "gen-1") == "continue"
    assert len(ops.arguments) == starts + 1 and ops.arguments[-1]["excluded_engines"] == ["claude"]
    assert supervisor.state.orchestrator == predecessor and supervisor.state.generation == 2
    assert supervisor.state.rejected_engines == {"claude": release}
    assert supervisor.state.launch_wait_until is None and supervisor.state.launch_wait_candidates is None


def test_stage_candidates_do_not_override_a_candidate_quota_wait(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = False

    def stage_candidates(*_args: object, **_kwargs: object) -> tuple[str, str]:
        nonlocal observed
        observed = True
        return "agy:model-b", "user"

    monkeypatch.setattr(config_resolution, "stage_model_candidates", stage_candidates)
    monkeypatch.setattr(sv.supervisor_payg, "usable", lambda *_args: [])
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    ops.quota[predecessor] = _waiting(now + 3600)
    ops.server_start = lambda _key, _arguments: _no_candidates(
        ("claude", "opus", "呼出元が外した"), ("codex", "model-a", _LIMITED)
    )
    assert supervisor.step(now, "gen-1") == "continue"
    assert supervisor.state.launch_wait_until is not None
    assert supervisor.state.launch_wait_candidates is None
    starts, observed = len(ops.arguments), False
    assert supervisor.step(now + sv.supervisor_payg.CHECK_SECONDS, "gen-1") == "continue"
    assert len(ops.arguments) == starts and not observed


def test_unchanged_explicit_candidate_does_not_repeat_unsuccessful_launches(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = "codex:model-a"
    interval = sv.supervisor_payg.CHECK_SECONDS

    def stage_candidates(_stage: str, *, filtered: list[str] | None = None) -> tuple[str, str]:
        assert filtered is None or not filtered
        return f"claude:opus,{current}", "explicit"

    monkeypatch.setattr(config_resolution, "stage_model_candidates", stage_candidates)
    monkeypatch.setattr(sv.supervisor_payg, "usable", lambda *_args: [])
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    ops.quota[predecessor] = _waiting(now + 3600)
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", "呼出元が外した"))
    assert supervisor.step(now, "gen-1") == "continue"
    assert supervisor.state.launch_wait_candidates == ["codex:model-a"]

    starts = len(ops.arguments)
    assert supervisor.step(now + interval, "gen-1") == "continue"
    assert len(ops.arguments) == starts

    current = "codex:model-b"
    assert supervisor.step(now + 2 * interval, "gen-1") == "continue"
    assert len(ops.arguments) == starts + 1
    assert supervisor.state.launch_wait_candidates == ["codex:model-b"]
    assert supervisor.step(now + 3 * interval, "gen-1") == "continue"
    assert len(ops.arguments) == starts + 1


def test_candidate_absence_is_saved_but_failed_reads_keep_the_last_observation(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    interval = sv.supervisor_payg.CHECK_SECONDS
    candidate = "codex:gpt-6.3-astra"
    candidates = "claude:opus," + candidate
    read_error = False

    def stage_candidates(_stage: str, *, filtered: list[str] | None = None) -> tuple[str, str]:
        assert filtered is None or not filtered
        if read_error:
            raise OSError("候補の照会不可")
        return candidates, "user"

    monkeypatch.setattr(config_resolution, "stage_model_candidates", stage_candidates)
    monkeypatch.setattr(sv.supervisor_payg, "usable", lambda *_args: [])
    supervisor, predecessor = _started(tmp_path, ops)
    now = NOW + 10
    ops.quota[predecessor] = _waiting(now + 3600)
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", "呼出元が外した"))
    assert supervisor.step(now, "gen-1") == "continue"
    assert supervisor.state.launch_wait_candidates == [candidate]
    starts = len(ops.arguments)

    read_error = True
    assert supervisor.step(now + interval, "gen-1") == "continue"
    assert supervisor.state.launch_wait_candidates == [candidate]
    assert len(ops.arguments) == starts

    read_error = False
    candidates = "claude:opus"
    assert supervisor.step(now + 2 * interval, "gen-1") == "continue"
    assert supervisor.state.launch_wait_candidates == []
    assert len(ops.arguments) == starts
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.state.launch_wait_candidates == []

    candidates += "," + candidate
    ops.server_start = None
    assert supervisor.step(now + 3 * interval, "gen-1") == "continue"
    assert len(ops.arguments) == starts + 1
    assert supervisor.state.orchestrator == predecessor and supervisor.state.generation == 2
    assert supervisor.state.rejected_engines == {"claude": now + 3600}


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
    """2026-12-09、利用枠で候補が残らない起動を失敗に数え、休みの通知を繰り返していた。  pyfltr: allow-comment"""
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
    """利用枠で候補が残らない起動は、ユーザーにできることが無いため、停止の回数に数えず通知もしない。  pyfltr: allow-comment"""
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "test", _GUARDED), ("codex", "model-a", _LIMITED))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    at = NOW
    for _ in range(sv.FAILURE_LIMIT + 2):
        assert supervisor.step(at, "gen-1") == "continue"
        at += sv.USAGE_LIMIT_WAIT_SECONDS
    assert not supervisor.state.failures and not ops.notified
    assert set(supervisor.state.rejected_engines) == {"claude", "codex"}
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
    """2026-12-09、agyの利用上限が理由の無い失敗として届き、利用枠の待ちにならなかった。  pyfltr: allow-comment"""
    agy = antigravity_cli.describe_quota("Third-party quota reached. Resets in 150h1m59s.", None)
    launch = _unavailable(("agy", "model-c", agy), ("claude", "test", _GUARDED), ("codex", "model-a", _LIMITED))
    assert supervisor_records.launch_quota(launch, ()) == (True, {"agy", "claude", "codex"})
    assert supervisor_records.launch_failure_reason(launch) == launch.state


def test_persistent_non_quota_launch_failure_notifies_once_with_the_reason(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """2026-12-09、agyの失敗と他のengineの利用枠が重なり、30分ごとに理由の無い休止の通知が届いていた。  pyfltr: allow-comment

    休止は自動で試し直すため通知しない。利用枠以外の同じ理由で起動できない状態が続いた時だけ、その理由を添えて1回通知する。
    """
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
    """各世代が25分生きて止まると、止まり続ける記録の間隔は休止と停止の窓をまたいで2時間近く空く。  pyfltr: allow-comment

    記録の間隔で止んだとみなして数え直すと、通知の上限に届かず永久に通知されない。
    """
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
    """agyの上限はモデルの系統ごとのため、engine全体を外さず、agents_serverの候補ごとの記録に任せる。  pyfltr: allow-comment"""
    agy = antigravity_cli.describe_quota("Third-party quota reached. Resets in 150h1m59s.", None)
    launch = _unavailable(("agy", "model-c", agy), ("claude", "test", _GUARDED), ("codex", "model-a", _LIMITED))
    ops.server_start = lambda _key, _arguments: launch
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(NOW, "gen-1") == "continue"
    assert set(supervisor.state.rejected_engines) == {"claude", "codex"}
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
    assert "agy" not in supervisor.state.rejected_engines
    assert supervisor.state.usage_limit_until is None, "agyの他のモデルが使えるため、解除まで待たない"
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
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    """2026-12-09、全候補が利用枠で塞がる間も30分ごとに後任の起動を試していた。  pyfltr: allow-comment"""
    agy = antigravity_cli.describe_quota("観測残量0%", None)
    earliest = NOW + 7 * 3600
    launch = _with_resets(
        _unavailable(("agy", "model-c", agy), ("codex", "model-a", _LIMITED)),
        {"model-c": NOW + 6 * 86400, "model-a": earliest},
    )
    ops.server_start = lambda _key, _arguments: launch
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(NOW, "gen-1") == "continue"
    assert supervisor.state.launch_wait_until == earliest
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
    assert supervisor.state.launch_wait_until == NOW + sv.USAGE_LIMIT_WAIT_SECONDS


def test_launch_refused_by_a_model_quota_waits_for_that_quota(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """全体の枠に余りがあっても、起動を断ったモデル別の枠が戻るまで、起動の間隔を縮めない。  pyfltr: allow-comment"""
    kind = "seven_day_overage_included"
    ops.server_start = lambda _key, _arguments: _no_candidates(("claude", "opus", f"429:{kind}"))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    for now in range(int(NOW), int(NOW) + 3 * 3600, 30):
        supervisor.step(now, "gen-1")
    assert len(ops.arguments) == 3 * 3600 // sv.USAGE_LIMIT_WAIT_SECONDS
    assert {checked for checked, _ in ops.recovery_checks} == {kind}


@pytest.mark.parametrize("resumed", [False, True])
def test_a_predecessor_that_resumes_before_the_handoff_starts_keeps_its_turn(
    tmp_path: pathlib.Path, ops: FakeOps, resumed: bool
) -> None:
    """後任を始められない間に解除されると、前任は次のturnを進めている。  pyfltr: allow-comment"""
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
    assert bool(supervisor.state.rejected_engines) is not resumed
