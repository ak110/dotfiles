from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import allocation_trigger, caller_credentials, steward
from agent_toolkit._atk import usage_control
from agent_toolkit._common import agents_db, connection_limit, delegated_session, runtime_environment, storage_locations


@pytest.fixture(name="spawned")
def _spawned(monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    monkeypatch.setattr(steward, "spawn", lambda *arguments, **options: calls.append((arguments, options)))
    monkeypatch.setattr(usage_control, "review_due", lambda: True)
    return calls


def _start(environment: dict[str, str], role: str | None = None) -> None:
    caller = runtime_environment.CallerContext(environment, pathlib.Path("/work"), parent_settings=json.dumps({"model": "x"}))
    with runtime_environment.bind(caller):
        allocation_trigger.after_start(caller, role, pathlib.Path("/kept"))


def test_a_due_review_runs_outside_the_starting_process(spawned: list[Any]) -> None:
    caller = runtime_environment.CallerContext(
        {"HOME": "/home/x", agents_db.AGENT_ENV: "a2-1", agents_db.RUN_ENV: "run"},
        pathlib.Path("/work"),
        parent_settings=json.dumps({"model": "x"}),
    )
    with runtime_environment.bind(caller):
        allocation_trigger.after_start(caller, "explore.subagent.md", pathlib.Path("/kept"), display_parent="a2-1")
    [(arguments, options)] = spawned
    assert arguments == ("allocation_review", str(pathlib.Path("/work")))
    assert options["plugin_root"] == pathlib.Path("/kept")
    environment = options["environment"]
    assert environment["HOME"] == "/home/x"
    assert environment[allocation_trigger.PARENT_SETTINGS_ENV] == json.dumps({"model": "x"})
    assert environment[allocation_trigger.DISPLAY_PARENT_ENV] == "a2-1"
    assert not environment.keys() & {agents_db.AGENT_ENV, agents_db.RUN_ENV}, "見直しの担当が、起動した担当の子になる"


@pytest.mark.parametrize("managed", [True, False])
def test_the_review_is_not_work_of_the_agent_that_triggered_it(
    spawned: list[Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: managed)
    inherited = {agents_db.AGENT_ENV: "a2-1", delegated_session.RERUN_CALLER: "orchestrator", "ANTHROPIC_API_KEY": "dummy"}
    _start({"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), **inherited})
    [(_arguments, options)] = spawned
    assert delegated_session.RERUN_CALLER not in options["environment"]
    assert ("ANTHROPIC_API_KEY" in options["environment"]) is not managed


@pytest.mark.parametrize("role", allocation_trigger.ROLES)
def test_the_review_does_not_start_another_review(spawned: list[Any], role: str) -> None:
    _start({}, f"{role}.subagent.md")
    assert not spawned


def test_a_conversation_fixed_to_one_connection_does_not_decide_the_allocation(spawned: list[Any]) -> None:
    _start({connection_limit.ENV: "claude:subscription"})
    assert not spawned


def test_an_isolated_store_does_not_spend_the_real_limits(spawned: list[Any]) -> None:
    isolated = {storage_locations.STORAGE_ROOT_ENV: "/isolated"}
    _start(isolated)
    assert not spawned
    _start({**isolated, storage_locations.ALLOW_ISOLATED_ALLOCATION_REVIEW_ENV: "1"})
    assert len(spawned) == 1


def test_a_review_that_is_not_due_starts_nothing(spawned: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_control, "review_due", lambda: False)
    _start({})
    assert not spawned


def test_a_failing_review_does_not_fail_the_start(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def fail() -> bool:
        raise KeyError("rejected")

    monkeypatch.setattr(usage_control, "review_due", fail)
    _start({})
    assert "見直しを始められません" in caplog.text
    assert "in fail" in caplog.text and "KeyError: 'rejected'" in caplog.text
