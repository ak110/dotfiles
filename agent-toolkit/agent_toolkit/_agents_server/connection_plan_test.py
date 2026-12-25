from __future__ import annotations

import ast
import itertools
import pathlib
import time

import pytest

from agent_toolkit._agents_server import claude, configured_model, connection_plan, resume_waits, state
from agent_toolkit._atk import claude_connection, claude_connection_plan, config_resolution
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing.agents_server_support import _manager_with_fake

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_KINDS: tuple[claude_connection.ConnectionKind, ...] = ("credits", "subscription", "payg")


def _failure(kind: str) -> dict[str, object]:
    if kind == "subscription":
        return {"message": "limit", "apiErrorStatus": 429}
    return {"message": "Credit balance is too low", "apiErrorStatus": 400}


def _session(tmp_path: pathlib.Path, current: str, failed: tuple[str, ...]) -> state.SessionState:
    session = state.SessionState("worker", str(tmp_path), engine="claude", claude_connection=current, model_type="execute")
    session.availability_checked = True
    session.status = "running"
    limit = UsageLimitState("rejected", "seven_day", int(time.time()) + 3 * 86400)
    session.usage_limit = limit if current == "subscription" else None
    for kind in failed:
        reason = "usage_limit" if kind == "subscription" else "api_credits"
        session.claude_blocks[kind] = claude_connection_plan.refused(kind, reason, time.time(), limit=limit)
    return session


@pytest.mark.parametrize("wait", [None, "always", "never"])
@pytest.mark.asyncio
async def test_every_scene_gives_the_same_connection_for_the_same_state(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, wait: str | None
) -> None:
    if wait is not None:
        limit_policies.use(monkeypatch, "claude", wait=wait)
    connections = tuple(claude_connection.Connection(kind) for kind in _KINDS)
    monkeypatch.setattr(claude_connection, "candidates", lambda *_a, **_kw: claude_connection.Candidates(connections))
    fits = other = False
    monkeypatch.setattr(config_resolution, "payg_turn_fits", lambda *_a, **_kw: fits)
    monkeypatch.setattr(configured_model, "has_other_pass1_candidate", lambda _session: other)
    monkeypatch.setattr(connection_plan, "_subscription_held", lambda _session: False)
    others = [subset for size in range(3) for subset in itertools.combinations(_KINDS, size)]
    async with _manager_with_fake("claude") as (owner, _backend), claude.ClaudeServerManager() as backend:
        for current, before, fits, other in itertools.product(_KINDS, others, (False, True), (False, True)):  # noqa: B007
            if current in before:
                continue
            case = (current, before, fits, other)
            stopped = _session(tmp_path, current, before)
            result = {"status": "failed", "agent_message": "", "error": _failure(current)}
            held = resume_waits.begin_usage_limit_wait(stopped, result)
            after_failure = stopped.claude_connection
            session = _session(tmp_path, current, (*before, current))
            during_wait = await owner._plan_during_wait(session)
            changed = await backend.connection_change(session)
            if isinstance(during_wait, claude_connection_plan.Move):
                following = during_wait.connection.kind
                assert stopped.claude_api_resume_pending and changed is not None, case
                selected = connection_plan.connection_for_turn(session, claude_connection.Connection(current))
                assert (after_failure, selected.kind) == (following, following), case
                continue
            assert not stopped.claude_api_resume_pending, case
            assert held is isinstance(during_wait, claude_connection_plan.Wait), case
            assert changed is None, "移る先がないのに、子を待つ会話を止める"
            waits = isinstance(during_wait, claude_connection_plan.Wait | claude_connection_plan.HandOff)
            assert after_failure == (during_wait.kind if waits else current), case
            assert configured_model.is_handoff_error(result["error"]) is isinstance(
                during_wait, claude_connection_plan.HandOff
            ), case


def test_only_the_plan_writes_the_connection_of_a_conversation() -> None:
    package = pathlib.Path(connection_plan.__file__).parent
    writers = {
        f"{source.name}:{function.name}"
        for source in package.glob("*.py")
        if not source.name.endswith("_test.py")
        for function in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Attribute) and node.attr == "claude_connection" and isinstance(node.ctx, ast.Store)
    }
    assert writers == {"connection_plan.py:use"}
