from __future__ import annotations

import datetime
import logging

import pytest

from agent_toolkit._agents_server import (
    antigravity,
    cli_turn,
    engine_availability,
    opencode,
    retained_results,
    session_listing,
    shared_layout,
    state,
)
from agent_toolkit._agents_server import status_file as subject_status_file

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_MANAGERS = (antigravity.AntigravityManager, opencode.OpenCodeManager)


def _failed(engine: str, error: dict[str, object], *, turn_seq: int = 1, observed: bool = False) -> state.SessionState:
    session = state.SessionState(session_id="s", cwd="/", engine=engine, status="failed", error=error)
    session.turn_seq = turn_seq
    if observed:
        session.observe_model_output()
    return session


def test_cli_turn_managers_have_no_fixed_turn_timeout() -> None:
    for manager in (cli_turn.CliTurnManager, *_MANAGERS):
        assert [name for name in dir(manager) if name.endswith("_TIMEOUT")] == []


@pytest.mark.parametrize("manager", _MANAGERS)
def test_failure_after_the_turn_started_keeps_the_candidate(manager: type[cli_turn.CliTurnManager]) -> None:
    errors: list[dict[str, object]] = [{"stderr": "boom"}, {"message": "TimeoutError"}, {"resultContract": "missing"}, {}]
    for error in errors:
        assert manager.unavailable_reason(_failed(manager.ENGINE, error, turn_seq=2)) is None
        assert manager.unavailable_reason(_failed(manager.ENGINE, error, observed=True)) is None


@pytest.mark.parametrize("manager", _MANAGERS)
def test_failure_before_any_output_excludes_the_candidate(manager: type[cli_turn.CliTurnManager]) -> None:
    assert manager.unavailable_reason(_failed(manager.ENGINE, {"stderr": "boom"})) == "boom"
    assert manager.unavailable_reason(_failed(manager.ENGINE, {"message": "TimeoutError"})) == "TimeoutError"
    assert manager.unavailable_reason(_failed(manager.ENGINE, {})) == f"{manager.ENGINE} CLI failed"


def test_antigravity_quota_and_model_rejection_exclude_even_after_the_turn_started() -> None:
    resets_at = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)).isoformat()
    quota = _failed(
        "agy", {"message": "Third-party quota reached.", "usageLimit": {"resets_at": resets_at}}, turn_seq=3, observed=True
    )
    reason = antigravity.AntigravityManager.unavailable_reason(quota)
    assert reason is not None and reason.startswith(antigravity.antigravity_cli.QUOTA_REASON_PREFIX)
    rejected = _failed("agy", {"message": '{"error": {"param": "model"}}'}, turn_seq=3, observed=True)
    assert antigravity.AntigravityManager.unavailable_reason(rejected) == engine_availability.ENGINE_MODEL_REJECTED_REASON


@pytest.mark.asyncio
async def test_failure_log_carries_the_message_when_stderr_is_empty(caplog: pytest.LogCaptureFixture) -> None:
    session = state.SessionState(session_id="s", cwd="/", engine="agy", model="gemini")
    with caplog.at_level(logging.ERROR, logger=cli_turn._LOG.name):  # noqa: SLF001  # 失敗ログの出力先を直接観測する
        cli_turn._record_failure(session, TimeoutError(), "")  # noqa: SLF001  # turn境界の失敗の記録を直接起こす
    record = next(record.getMessage() for record in caplog.records if "cli_session_failure" in record.getMessage())
    assert "message=TimeoutError" in record
    assert session.status == "failed"


def test_status_file_keeps_the_error_of_a_terminal_session() -> None:
    failed = state.SessionState(session_id="s", cwd="/", engine="agy", status="failed", error={"message": "TimeoutError"})
    assert subject_status_file._serialize_retained_session(failed)["error"] == {"message": "TimeoutError"}  # noqa: SLF001
    running = state.SessionState(session_id="r", cwd="/", engine="agy", status="running", error={"message": "x"})
    assert "error" not in subject_status_file._serialize_retained_session(running)  # noqa: SLF001
    completed = state.SessionState(session_id="c", cwd="/", engine="agy", status="completed")
    assert "error" not in subject_status_file._serialize_retained_session(completed)  # noqa: SLF001


def test_retained_session_returns_the_error() -> None:
    result = {
        "status": "failed",
        "owner_status_file": "writer.json",
        "turn_seq": 1,
        "finalized_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "agent_message": "",
        "error": {"message": "TimeoutError"},
    }
    retained_results.publish_result(shared_layout.results_directory("root", None) / "failed-session.json", result)
    shown = session_listing.retained_session("root", "failed-session")
    assert shown is not None and shown["error"] == {"message": "TimeoutError"}
