"""agyの利用上限を利用枠の除外として扱う経路を検証する。

2026-12-09、ACPが上限の拒否を本文と`end_turn`で返し、返却形式の回復を経て
理由の無い失敗（`agy CLI failed`）になっていた。  pyfltr: allow-comment
"""

import asyncio
import datetime
import os
import pathlib
import stat
import sys
import time

import pytest

from agent_toolkit._agents_server import (
    antigravity,
    backends,
    cli_turn,
    engine_availability,
    launch_admission,
    session_errors,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._atk import (
    antigravity_usage,
    candidate_exclusions,
    config,
    config_resolution,
    config_screen,
    config_stage_models,
)
from agent_toolkit._common import antigravity_cli, quota_failure, unavailable_candidates, usage_observation
from agent_toolkit._testing import isolation
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _install_backend, _manager_with_fake

# agy 1.5.27のACPが`agent_message_chunk`で返した本文（2026-12-09、euryale）。 pyfltr: allow-comment
_NOTICE_CHUNK = (
    "\n⚠ Third-party quota reached. Please switch to Gemini models or upgrade your subscription to increase your limits."
    " Resets in 150h1m59s.\n"
)

_FAKE_AGY = """#!{python}
import json
import sys

def emit(**fields):
    print(json.dumps({{"jsonrpc": "2.0", **fields}}), flush=True)

for line in sys.stdin:
    message = json.loads(line)
    match message["method"]:
        case "initialize":
            emit(id=message["id"], result={{"protocolVersion": 1, "agentCapabilities": {{"loadSession": True}}}})
        case "session/new":
            emit(id=message["id"], result={{"sessionId": "conv-1"}})
        case "session/set_config_option":
            emit(id=message["id"], result={{}})
        case "session/prompt":
            for text in {chunks!r}:
                update = {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": text}}}}
                emit(method="session/update", params={{"sessionId": "conv-1", "update": update}})
            emit(id=message["id"], result={{"stopReason": "end_turn"}})
"""

# 通知が複数のチャンクに分かれても、起動の判定を終了まで待たせる。 pyfltr: allow-comment
_CHUNKINGS = pytest.mark.parametrize(
    "chunks",
    [[_NOTICE_CHUNK], ["\n⚠ Third-party quota ", _NOTICE_CHUNK.split("quota ", 1)[1]]],
    ids=["whole", "split"],
)


def _quota_session(message: str = _NOTICE_CHUNK) -> shared_state.SessionState:
    session = shared_state.SessionState(session_id="conv-1", cwd=".", engine="agy", agent_message=message)
    result = antigravity.result_values(session, {"stopReason": "end_turn"})
    session.status, session.error = result["status"], result["error"]
    return session


def test_quota_notice_ends_the_turn_as_a_quota_failure() -> None:
    before = datetime.datetime.now(datetime.UTC)
    session = _quota_session()
    assert session.status == "failed"
    resets_at = engine_availability.usage_limit_resets_at(session.error["usageLimit"])
    assert resets_at is not None
    expected = before + datetime.timedelta(hours=150, minutes=1, seconds=59)
    assert expected <= resets_at < expected + datetime.timedelta(minutes=1)
    assert session.error["message"].startswith("Third-party quota reached.")


def test_quota_reason_is_a_quota_exclusion_with_the_reset_time() -> None:
    session = _quota_session()
    reason = antigravity.AntigravityManager.unavailable_reason(session)
    assert reason is not None and reason.startswith(antigravity_cli.QUOTA_REASON_PREFIX)
    assert "次回リセット=" in reason and "不明" not in reason and "Resets in 150h1m59s" in reason
    assert candidate_exclusions.quota_exclusion("agy", reason)
    assert not candidate_exclusions.quota_exclusion("agy", "agy CLI failed")


def test_quota_record_is_retained_until_the_reset() -> None:
    session = _quota_session()
    now = datetime.datetime.now(datetime.UTC)
    retained = engine_availability.limit_retained_until(session, now)
    assert retained is not None and retained - now > datetime.timedelta(hours=150)
    for text in ("Third-party quota reached.", "Third-party quota reached. Resets in soon."):
        unknown = _quota_session(f"\n⚠ {text}\n")
        assert unknown.status == "failed"
        assert engine_availability.limit_retained_until(unknown, now) is None
        assert "次回リセット=不明" in (antigravity.AntigravityManager.unavailable_reason(unknown) or "")


def test_reset_time_reads_days_and_rejects_a_notice_without_units() -> None:
    now = datetime.datetime(2026, 12, 9, tzinfo=datetime.UTC)
    days = antigravity_cli.quota_resets_at("Third-party quota reached. Resets in 2d3h.", now)
    assert days == now + datetime.timedelta(days=2, hours=3)
    assert antigravity_cli.quota_resets_at("Third-party quota reached. Resets in 2w.", now) is None


@pytest.mark.parametrize(
    "message",
    [
        "状態: completed\n結果: 上限の通知文（⚠ Third-party quota reached）を調べた",
        "⚠ quota reached と書かれた行を引用した\n状態: completed",
        "状態: completed\n結果: 試験の対象を調べた\n⚠ quota exceeded for the API under test",
    ],
)
def test_model_text_that_mentions_the_notice_is_not_a_quota_failure(message: str) -> None:
    assert _quota_session(message).status == "completed"


def test_result_contract_failure_reason_names_the_contract_without_the_body() -> None:
    session = shared_state.SessionState(
        session_id="conv-1",
        cwd=".",
        engine="agy",
        status="failed",
        agent_message="途中まで調べた\n最後の出力",
        error={"resultContract": "状態の行がありません", "nextAction": "形式を直す"},
    )
    reason = cli_turn.CliTurnManager.unavailable_reason(session)
    assert reason == "agyの返却が形式を満たさない: 状態の行がありません"
    assert not candidate_exclusions.quota_exclusion("agy", reason)


def _install_fake_agy(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, chunks: list[str]) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "agy"
    fake.write_text(_FAKE_AGY.format(python=sys.executable, chunks=chunks), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(tmp_path / "agy-home"))


@_CHUNKINGS
@pytest.mark.asyncio
async def test_acp_quota_notice_fails_the_start_without_result_contract_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, chunks: list[str]
) -> None:
    _install_fake_agy(tmp_path, monkeypatch, chunks)
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("調査", str(tmp_path), "claude-sonnet-5-5", "medium")
        async with asyncio.timeout(10):
            while not session.terminal:
                await asyncio.sleep(0.01)
        assert session.status == "failed" and session.turn_seq == 1
        assert not session.model_output_observed, "起動の判定が終了まで待てるよう、通知をモデル出力として扱わない"
        reason = backend.unavailable_reason(session)
        assert reason is not None and candidate_exclusions.quota_exclusion("agy", reason)


@_CHUNKINGS
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_start_at_the_agy_limit_reports_a_quota_failure_and_records_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, chunks: list[str]
) -> None:
    _install_fake_agy(tmp_path, monkeypatch, chunks)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", asyncio.subprocess.create_subprocess_exec)
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 10.0)
    candidate = ("agy", "claude-sonnet-5-5", "medium")
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [candidate])
    async with server_manager.AgentsServerManager() as manager:
        response = await manager.start("execute", "作業", str(tmp_path))
        assert response["status"] == "failed"
        session = manager.sessions[response["session_id"]]
        failure = quota_failure.classify(session.error, engine="agy")
        assert failure is not None and failure.kind == quota_failure.USAGE_LIMIT and failure.resets_at is not None
    later = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
    recorded = unavailable_candidates.load_unavailable_candidates("execute", "delegate", now=later)
    assert candidate_exclusions.quota_exclusion("agy", recorded[candidate]), "解除まで次の起動の前に外す"


def _observe_agy(used_percent: float, resets_at: float, *, observed_at: float) -> None:
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "agy",
                antigravity_cli.USAGE_ACCOUNT,
                "3p-weekly",
                used_percent,
                resets_at,
                observed_at,
                duration_seconds=604_800.0,
                group="claude-opus-5-5,claude-sonnet-5-5",
                limit_name="Claude and GPT models",
            )
        ],
        setting_signature="test",
        active_seconds=0.0,
    )


@pytest.mark.parametrize(
    ("model", "used_percent", "starts"),
    [
        ("claude-sonnet-5-5", 100.0, False),
        ("gemini-4-neon", 100.0, True),
        ("claude-sonnet-5-5", 40.0, True),
    ],
    ids=["exhausted_group", "other_group", "remaining"],
)
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_observed_exhausted_agy_group_is_not_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, model: str, used_percent: float, starts: bool
) -> None:
    """2026-12-09、agyの枠切れを観測で外せず、空の会話の起動が約100世代続いた。  pyfltr: allow-comment"""
    now = time.time()
    resets_at = now + 5 * 86400
    _observe_agy(used_percent, resets_at, observed_at=now)
    candidate = ("agy", model, "medium")
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [candidate])
    async with _manager_with_fake("claude") as (manager, _claude):
        agy = FakeBackend(manager.sessions, "agy", "reply_started")
        _install_backend(manager, "agy", agy)
        if starts:
            assert (await manager.start("execute", "作業", str(tmp_path)))["engine"] == "agy"
        else:
            with pytest.raises(session_errors.CandidatesQuotaExhausted) as raised:
                await manager.start("execute", "作業", str(tmp_path))
            failure = session_errors.start_failure(raised.value)
            assert failure is not None and failure["kind"] == "quota_exhausted"
            (item,) = failure["excluded"]
            assert item["reason"].startswith(antigravity_cli.QUOTA_REASON_PREFIX)
            assert datetime.datetime.fromisoformat(item["resets_at"]).timestamp() == pytest.approx(resets_at)
    assert bool(agy.start_calls) is starts
    if not starts:
        before_reset = datetime.datetime.fromtimestamp(resets_at - 60, datetime.UTC)
        recorded = unavailable_candidates.load_unavailable_candidates("execute", "delegate", now=before_reset)
        assert candidate in recorded, "解除の時刻まで記録を保つ"


@pytest.mark.parametrize("action", ["set", "temporary"])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_exhausted_writing_candidates_do_not_use_the_allocation(monkeypatch, tmp_path, action):
    now = time.time()
    _observe_agy(100.0, now + 86400, observed_at=now)
    value = "agy:claude-sonnet-5-5/medium"
    monkeypatch.setitem(config_stage_models.MODEL_CATALOGS, "agy", lambda: {"claude-sonnet-5-5": ["medium"]})
    monkeypatch.setattr(config_resolution, "_allocated_stage_candidates", lambda *_: "claude:opus/medium")
    config_screen.update_settings({"action": action, "key": "write_models", "value": value})
    assert config_resolution.stage_model_candidates("write") == (value, "user" if action == "set" else "temporary")
    async with _manager_with_fake("claude") as (writer, other):
        agy = FakeBackend(writer.sessions, "agy", "reply_started")
        _install_backend(writer, "agy", agy)
        with pytest.raises(session_errors.CandidatesQuotaExhausted) as refused:
            await writer.start("write", "文面", str(tmp_path), launch_kind="write")
        guidance = refused.value.next_action
        assert "下書き" in guidance and "handoff_from" not in guidance and "起動" not in guidance
        assert not other.start_calls and not agy.start_calls


@pytest.mark.usefixtures("agents_server_isolation")
def test_stale_exhausted_observation_is_refreshed_before_excluding(monkeypatch: pytest.MonkeyPatch) -> None:
    """古い観測で外し続けず、取り直して回復を見たら起動を試させる。  pyfltr: allow-comment"""
    isolation.allow_usage_refresh(monkeypatch)
    now = time.time()
    _observe_agy(100.0, now + 86400, observed_at=now - usage_observation.FRESH_SECONDS - 1)
    refreshed: list[bool] = []

    def recovered() -> list[usage_observation.QuotaWindow]:
        refreshed.append(True)
        _observe_agy(0.0, now + 86400, observed_at=now)
        return []

    monkeypatch.setattr(antigravity_usage, "refresh_antigravity", recovered)
    assert antigravity_usage.antigravity_exhausted_until("claude-sonnet-5-5", now=now) is None
    assert refreshed == [True]
    assert antigravity_usage.antigravity_exhausted_until(None, now=now) is None, "モデルの分からない候補は試す"


@pytest.mark.usefixtures("agents_server_isolation")
def test_stale_exhausted_observation_after_failed_refresh_is_judged_without_refetching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取得が失敗し続けても、2回目の起動は取得を待たずに直近の観測で外す。  pyfltr: allow-comment"""
    isolation.allow_usage_refresh(monkeypatch)
    now = time.time()
    resets_at = now + 86400
    _observe_agy(100.0, resets_at, observed_at=now - usage_observation.FRESH_SECONDS - 1)
    calls: list[bool] = []

    def failing() -> list[usage_observation.QuotaWindow]:
        calls.append(True)
        raise ValueError("Antigravityの利用枠を取得できません（終了1）")

    monkeypatch.setattr(antigravity_usage, "refresh_antigravity", failing)
    for _ in range(2):
        with pytest.raises(backends.StartCandidateUnavailable) as raised:
            launch_admission.check_antigravity_quota("claude-sonnet-5-5")
        assert raised.value.retain_until is not None
        assert raised.value.retain_until.timestamp() == pytest.approx(resets_at)
    assert calls == [True]


@pytest.mark.usefixtures("agents_server_isolation")
def test_each_agy_family_window_is_updated_only_by_its_own_observation() -> None:
    """系統ごとの窓はその系統の観測だけで置き換わり、他系統の観測や未取得の系統を枯渇の根拠にしない。  pyfltr: allow-comment"""

    def window(window_id: str, group: str, used: float, resets_at: float, observed_at: float) -> usage_observation.QuotaWindow:
        return usage_observation.QuotaWindow(
            "agy",
            antigravity_cli.USAGE_ACCOUNT,
            window_id,
            used,
            resets_at,
            observed_at,
            duration_seconds=18_000.0,
            group=group,
        )

    now = time.time()
    third_party, gemini = "claude-sonnet-5-5", "gemini-4-neon"
    usage_observation.observe(
        [window("3p-5h", third_party, 100.0, now + 3600, now - 60)], setting_signature="test", active_seconds=0.0
    )
    assert antigravity_usage.antigravity_exhausted_until(gemini, now=now) is None, "未取得の系統は枯渇扱いしない"
    usage_observation.observe(
        [window("gemini-5h", gemini, 10.0, now + 7200, now - 30)], setting_signature="test", active_seconds=0.0
    )
    assert antigravity_usage.antigravity_exhausted_until(third_party, now=now) == pytest.approx(now + 3600)
    assert antigravity_usage.antigravity_exhausted_until(gemini, now=now) is None
    usage_observation.observe(
        [window("3p-5h", third_party, 0.0, now + 18_000, now)], setting_signature="test", active_seconds=0.0
    )
    assert antigravity_usage.antigravity_exhausted_until(third_party, now=now) is None, "予定より前の回復も最新の観測を使う"


# agy（2026-12-16、euryale）が`agy:claude-opus-5-5`の起動直後に返した本文。`quota`の語を含まない。 pyfltr: allow-comment
_THIRD_PARTY_NOTICE = (
    "\n⚠ 5-hour third-party usage limit reached. Switch to Gemini models or wait for your limit to reset. Resets in 2h38m53s.\n"
)


def test_third_party_usage_limit_notice_is_a_quota_failure() -> None:
    before = datetime.datetime.now(datetime.UTC)
    session = _quota_session(_THIRD_PARTY_NOTICE)
    assert session.status == "failed"
    resets_at = engine_availability.usage_limit_resets_at(session.error["usageLimit"])
    expected = before + datetime.timedelta(hours=2, minutes=38, seconds=53)
    assert resets_at is not None and expected <= resets_at < expected + datetime.timedelta(minutes=1)
    reason = antigravity.AntigravityManager.unavailable_reason(session)
    assert reason is not None and candidate_exclusions.quota_exclusion("agy", reason)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_third_party_limit_excludes_the_same_group_until_the_reset(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上限を受けた候補だけでなく、同じ上限を共有する他のモデル・工程の候補もリセットまで外す。  pyfltr: allow-comment

    2026-12-16、`/usage`が残81.96%を示す間に`agy:claude-opus-5-5`のレーン担当4件が起動直後に上限で失敗した。
    """
    now = time.time()
    _observe_agy(18.04, now + 3 * 86400, observed_at=now)
    _install_fake_agy(tmp_path, monkeypatch, [_THIRD_PARTY_NOTICE])
    candidate = ("agy", "claude-opus-5-5", "medium")
    with monkeypatch.context() as first_start:
        first_start.setattr(asyncio, "create_subprocess_exec", asyncio.subprocess.create_subprocess_exec)
        first_start.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 10.0)
        first_start.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [candidate])
        async with server_manager.AgentsServerManager() as manager:
            response = await manager.start("execute", "作業", str(tmp_path))
            assert response["status"] == "failed"
    expected = now + 2 * 3600 + 38 * 60 + 53
    later = time.time()
    assert antigravity_usage.antigravity_exhausted_until("claude-sonnet-5-5", now=later) == pytest.approx(expected, abs=60)
    assert antigravity_usage.antigravity_exhausted_until("gemini-4-neon", now=later) is None, "Gemini系は外さない"
    sonnet = ("agy", "claude-sonnet-5-5", "medium")
    gemini = ("agy", "gemini-4-neon", "medium")
    async with _manager_with_fake("claude") as (manager, _claude):
        agy = FakeBackend(manager.sessions, "agy", "reply_started")
        _install_backend(manager, "agy", agy)
        monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [sonnet])
        with pytest.raises(session_errors.CandidatesQuotaExhausted) as raised:
            await manager.start("review", "確認", str(tmp_path))
        failure = session_errors.start_failure(raised.value)
        assert failure is not None and failure["kind"] == "quota_exhausted"
        (item,) = failure["excluded"]
        assert item["reason"].startswith(antigravity_cli.QUOTA_REASON_PREFIX) and "次回リセット=" in item["reason"]
        assert datetime.datetime.fromisoformat(item["resets_at"]).timestamp() == pytest.approx(expected, abs=60)
        assert not agy.start_calls, "同じ系統の別モデル・別工程は起動を試さない"

        monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [sonnet, gemini])
        started = await manager.start("review", "確認", str(tmp_path))
        assert started["engine"] == "agy" and started["model"] == "gemini-4-neon"
        assert [call[0] for call in agy.start_calls] == ["gemini-4-neon"]
    assert antigravity_usage.antigravity_exhausted_until("claude-sonnet-5-5", now=expected + 60) is None, "リセット後は再び試す"
