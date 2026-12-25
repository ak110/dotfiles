from __future__ import annotations

import asyncio
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit._agents_server import configured_model, connection_plan, resume_waits, state, turn_state
from agent_toolkit._atk import claude_connection, config_resolution
from agent_toolkit._common import payg_spending, state_paths
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import agents_server_support, connection_checks

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

_KINDS: tuple[claude_connection.ConnectionKind, ...] = ("subscription", "payg")


class _Budget:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.room = False
        monkeypatch.setattr(claude_connection, "candidates", self._candidates)
        monkeypatch.setattr(config_resolution, "payg_turn_fits", lambda *_a, **_kw: self.room)
        monkeypatch.setattr(configured_model, "has_other_pass1_candidate", lambda _session: False)

    def _candidates(self, *_args: object, **_kwargs: object) -> claude_connection.Candidates:
        kinds = _KINDS if self.room else _KINDS[:1]
        return claude_connection.Candidates(tuple(claude_connection.Connection(kind, f"{kind}.env") for kind in kinds))


def _waiting(tmp_path: pathlib.Path, *, hours: float = 72) -> state.SessionState:
    assert state_paths.state_dir().is_relative_to(tmp_path)
    session = state.SessionState("limited", str(tmp_path), engine="claude", claude_connection="subscription")
    session.model_type = "orchestrate"
    session.availability_checked = True
    session.status = "running"
    session.usage_limit = UsageLimitState("rejected", "seven_day", int(resume_waits.time.time() + hours * 3600))
    failure = {"status": "failed", "agent_message": "", "error": {"message": "limit", "apiErrorStatus": 429}}
    assert resume_waits.begin_usage_limit_wait(session, failure)
    assert session.usage_limit_resume_at is not None
    return session


async def test_room_restored_resumes_once_before_the_reset(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    budget = _Budget(monkeypatch)
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        session = _waiting(tmp_path)
        manager.sessions[session.session_id] = session
        resumed: list[tuple[str | None, str | None]] = []
        release = asyncio.Event()

        async def resume(session_id: str, prompt: Any, *_args: object, **_kwargs: object) -> state.SessionState:
            resumed.append((session.claude_connection, session.claude_api_env_file))
            await release.wait()
            session.clear_hold()
            return session

        monkeypatch.setattr(backend, "resume", resume, raising=False)

        await manager._advance_child_session_wait(session)
        assert not resumed, "予定の時刻までは確かめない"
        await connection_checks.check_wait(manager, session)
        assert not resumed and isinstance(session.hold, turn_state.UsageLimitWait)
        assert session.hold.check_at is not None
        assert session.hold.check_at > asyncio.get_running_loop().time(), "余地がなければ次の予定まで待つ"

        budget.room = True
        checking = asyncio.create_task(connection_checks.check_wait(manager, session))
        while not resumed:
            await asyncio.sleep(0.01)
        ticks = [asyncio.create_task(manager._advance_child_session_wait(session)) for _ in range(3)]
        release.set()
        await asyncio.gather(checking, *ticks)
        await manager._advance_child_session_wait(session)
        assert resumed == [("payg", "payg.env")], "同時の点検でも再開は1回"
        assert session.claude_blocks["subscription"].active(time.time()), "解除後はサブスクリプションへ戻す"


async def test_budget_refusal_returns_to_the_same_wait(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    budget = _Budget(monkeypatch)
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        session = _waiting(tmp_path)
        manager.sessions[session.session_id] = session
        turn = (session.turn_seq, session.started_at)
        assert session.usage_limit is not None
        reset = session.usage_limit.resets_at

        async def refuse(*_args: object, **_kwargs: object) -> state.SessionState:
            session.turn_seq += 1
            session.clear_hold()
            raise payg_spending.Refused("週予算を超える")

        monkeypatch.setattr(backend, "resume", refuse, raising=False)
        budget.room = True
        await connection_checks.check_wait(manager, session)
        assert session.status == "running" and session.usage_limit_resume_at is not None
        assert (session.turn_seq, session.started_at, session.claude_connection) == (*turn, "subscription")
        assert session.usage_limit is not None and session.usage_limit.resets_at is not None and reset is not None
        assert abs(session.usage_limit.resets_at - reset) <= 1
        assert "payg" not in connection_plan.failure_details(session), "予算の拒否を接続の失敗とみなさない"
        assert session.api_error is not None and "週予算を超える" in session.api_error["payg_reason"]
        assert session.api_error["payg_check_at"]
