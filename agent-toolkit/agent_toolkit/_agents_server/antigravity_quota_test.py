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

import pytest

from agent_toolkit._agents_server import antigravity, cli_turn, engine_availability
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._atk import candidate_exclusions, config
from agent_toolkit._common import antigravity_cli, quota_failure, unavailable_candidates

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
            emit(id=message["id"], result={{"protocolVersion": 1}})
        case "session/new":
            emit(id=message["id"], result={{"sessionId": "conv-1"}})
        case "session/set_config_option":
            emit(id=message["id"], result={{}})
        case "session/prompt":
            update = {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": {chunk!r}}}}}
            emit(method="session/update", params={{"sessionId": "conv-1", "update": update}})
            emit(id=message["id"], result={{"stopReason": "end_turn"}})
"""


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
    unknown = _quota_session("\n⚠ Third-party quota reached.\n")
    assert engine_availability.limit_retained_until(unknown, now) is None
    assert "次回リセット=不明" in (antigravity.AntigravityManager.unavailable_reason(unknown) or "")


@pytest.mark.parametrize(
    "message",
    [
        "状態: completed\n結果: 上限の通知文（⚠ Third-party quota reached）を調べた",
        "⚠ quota reached と書かれた行を引用した\n状態: completed",
    ],
)
def test_model_text_that_mentions_the_notice_is_not_a_quota_failure(message: str) -> None:
    assert _quota_session(message).status == "completed"


def test_result_contract_failure_keeps_the_diagnostic_body() -> None:
    session = shared_state.SessionState(
        session_id="conv-1",
        cwd=".",
        engine="agy",
        status="failed",
        agent_message="途中まで調べた\n最後の出力",
        error={"resultContract": "状態の行がありません", "nextAction": "形式を直す"},
    )
    reason = cli_turn.CliTurnManager.unavailable_reason(session)
    assert reason == "agyの返却が形式を満たさない: 状態の行がありません（本文の末尾: 途中まで調べた 最後の出力）"
    assert not candidate_exclusions.quota_exclusion("agy", reason)


def _install_fake_agy(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "agy"
    fake.write_text(_FAKE_AGY.format(python=sys.executable, chunk=_NOTICE_CHUNK), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(tmp_path / "agy-home"))


@pytest.mark.asyncio
async def test_acp_quota_notice_fails_the_start_without_result_contract_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_agy(tmp_path, monkeypatch)
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("調査", str(tmp_path), "claude-sonnet-5-5", "medium")
        async with asyncio.timeout(10):
            while not session.terminal:
                await asyncio.sleep(0.01)
        assert session.status == "failed" and session.turn_seq == 1
        assert not session.model_output_observed, "起動の判定が終了まで待てるよう、通知をモデル出力として扱わない"
        reason = backend.unavailable_reason(session)
        assert reason is not None and candidate_exclusions.quota_exclusion("agy", reason)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_start_at_the_agy_limit_reports_a_quota_failure_and_records_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_agy(tmp_path, monkeypatch)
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
