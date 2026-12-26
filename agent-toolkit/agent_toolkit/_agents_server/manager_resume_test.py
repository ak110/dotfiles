from __future__ import annotations

import asyncio
import dataclasses
import json
import pathlib
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    agents_wait,
    result_projection,
    shared_roots,
    state,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._common import session_registry
from agent_toolkit._testing import legacy_registry, legacy_status_files, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _LAUNCH_VALUES,
    ConcurrentOwnerGoneBackend,
    FakeBackend,
    _complete,
    _expire_launched_session,
    _install_backend,
    _restart_with_registry_record,
    _resume_test_manager,
    install_backend,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.parametrize("outcome", ["completed", "execution-failed", "start-failed", "ambiguous"])
@pytest.mark.parametrize("finish_before_response", [True, False])
@pytest.mark.asyncio
async def test_reply_delivery_is_independent_of_turn_terminal(
    outcome: str,
    finish_before_response: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    async with _resume_test_manager(monkeypatch, tmp_path) as (manager, writer):
        identifier = "reply-order-session"
        previous = state.SessionState(identifier, str(tmp_path), engine="codex", turn_seq=1)
        _complete(previous, message="前ターンの結果")
        saved = state.SessionResumeState.from_session(previous)
        manager.expired_sessions[identifier] = saved
        backend = FakeBackend(manager.sessions, "codex")
        install_backend(manager, "codex", backend)

        def finish(session: state.SessionState) -> None:
            _complete(
                session, message="新ターンの結果", error={"message": "実行失敗"} if outcome == "execution-failed" else None
            )

        async def resume(
            session_id: str, prompt: state.ResumePrompt, cwd: str, model: str | None, effort: str | None, **_kwargs: Any
        ) -> state.SessionState:
            session = state.SessionState(session_id, cwd, model=model, effort=effort, engine="codex", turn_seq=2)
            manager.sessions[session_id] = session
            state.initialize_turn(session)
            if outcome in {"start-failed", "ambiguous"}:
                prompt.record_delivery("reply_failed" if outcome == "start-failed" else "reply_ambiguous")
                if outcome == "start-failed":
                    _complete(session, message="", error={"message": "開始不能"})
                else:
                    session.record_turn_ambiguous()
            else:

                async def accept(_text: str) -> None:
                    if finish_before_response:
                        finish(session)

                await prompt.deliver(accept)
            return session

        monkeypatch.setattr(backend, "resume", resume)
        response = await manager.send_message(identifier, "再開要求")
        expected = {"start-failed": "reply_failed", "ambiguous": "reply_ambiguous"}.get(outcome, "reply_started")
        assert response["delivery"] == expected
        assert response["previous_result"]["agent_message"] == "前ターンの結果"
        session = manager.sessions[identifier]
        if outcome in {"completed", "execution-failed"}:
            if not finish_before_response:
                finish(session)
            result = await manager_conversation.wait(manager)
            assert result["agent_message"] == "新ターンの結果"
            assert result["status"] == ("failed" if outcome == "execution-failed" else "completed")
        assert bool(session.followup_prompts) is (expected != "reply_failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude"])
async def test_expired_multi_turn_session_resumes_and_agents_wait_observes_result(
    engine: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = legacy_status_files.StatusFile(
        {},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    async with legacy_status_files.serving(writer) as manager:
        backend = FakeBackend(manager.sessions, engine)
        _install_backend(manager, engine, backend)
        writer.flush()
        session = state.SessionState("saved-session", str(tmp_path), engine=engine, turn_seq=4)
        session.result_contract_recovery_consumed = True
        _complete(session, message="期限切れ結果")
        session.retention_deadline = asyncio.get_running_loop().time() - 1
        manager.sessions[session.session_id] = session

        response = await manager.send_message("saved-session", "続行")

        assert response == {
            "delivery": "reply_started",
            "label": "",
            "previous_result": {"status": "completed", "agent_message": "期限切れ結果"},
        }
        assert backend.resume_calls == ["saved-session"]
        assert "saved-session" not in manager.expired_sessions

        writer.flush()
        polling = asyncio.Event()
        loop = asyncio.get_running_loop()

        def poll_seconds(_elapsed: float) -> float:
            loop.call_soon_threadsafe(polling.set)
            return 0.01

        monkeypatch.setattr(agents_wait, "_poll_seconds", poll_seconds)
        monkeypatch.setattr(agents_wait, "_POLL_MAX_SECONDS", 0.01)
        monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 30)
        wait_task = asyncio.create_task(
            asyncio.to_thread(
                agents_wait.wait_for_result,
                environment={"CLAUDE_CODE_SESSION_ID": "root-session"},
                state_root=tmp_path,
            )
        )
        await asyncio.wait_for(polling.wait(), 15)
        assert not wait_task.done()

        resumed = manager.sessions[session.session_id]
        assert not resumed.result_contract_recovery_consumed
        _complete(resumed, message="再開結果")
        writer.flush()

        assert await wait_task == 0
        result = json.loads(capsys.readouterr().out)
        assert result["agent_message"] == "再開結果"
        assert resumed.turn_seq == 5
        assert {"turn_seq", "finalized_at"}.isdisjoint(result)
        await manager.close()


@pytest.mark.asyncio
async def test_resumed_session_keeps_created_at_in_status_file(tmp_path: pathlib.Path) -> None:
    writer = legacy_status_files.StatusFile(
        {},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    async with legacy_status_files.serving(writer) as manager:
        backend = FakeBackend(manager.sessions, "claude")
        _install_backend(manager, "claude", backend)
        writer.flush()
        session = state.SessionState("created-session", str(tmp_path), engine="claude", turn_seq=2)
        session.created_at = "2026-09-25T21:58:13+00:00"
        _complete(session, message="前のターン")
        session.retention_deadline = asyncio.get_running_loop().time() - 1
        manager.sessions[session.session_id] = session

        response = await manager.send_message("created-session", "続行")
        assert response["delivery"] == "reply_started"
        assert response["previous_result"]["agent_message"] == "前のターン"
        writer.flush()

        resumed = manager.sessions["created-session"]
        assert resumed.created_at == "2026-09-25T21:58:13+00:00"
        projected = json.loads(writer.path.read_text(encoding="utf-8"))["sessions"]
        entry = next(item for item in projected if item["session_id"] == "created-session")
        assert entry["created_at"] == "2026-09-25T21:58:13+00:00"
        assert entry["started_at"] != entry["created_at"]
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["lane-01-exec-review", "lane-01-reader-fit-review"])
@pytest.mark.parametrize(
    "prepare_resume",
    [
        pytest.param(_expire_launched_session, id="retention-expired"),
        pytest.param(_restart_with_registry_record, id="registry-after-restart"),
    ],
)
async def test_resumed_session_keeps_every_launch_info_item(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    label: str,
    prepare_resume: Callable[[server_manager.AgentsServerManager, state.SessionState], None],
) -> None:
    expected_launch = {**_LAUNCH_VALUES, "label": label}
    launch_values: dict[str, Any] = {
        **expected_launch,
        "explicit_role_model": True,
        "task_role": f"{label.removeprefix('lane-01-')}.subagent.md",
        "followup_prompts": ("先行追送",),
        "final_responses": ((1, "先行応答"),),
        "terminal_error": None,
        "launch_preference": {"preferred": {"engine": "codex", "model": "first", "effort": "high"}, "reason": "unavailable"},
        "last_model_response_at": "2026-09-25T21:58:15+00:00",
        "handoff_predecessor": "previous-session",
        "preferred_codex_quota": {"limit_type": "five_hour"},
        "effort_levels": ("low", "medium", "high"),
        "effort_history": (("2026-09-25T21:58:14+00:00", "low", "medium", "parent"),),
        "model_output_observed": True,
    }
    assert set(launch_values) == {field.name for field in dataclasses.fields(session_registry.LaunchInfo)}
    async with _resume_test_manager(monkeypatch, tmp_path) as (manager, writer):
        session = state.SessionState("launched-session", str(tmp_path), engine="claude", turn_seq=2, **launch_values)
        _complete(session, message="前のターン")
        expected_info = dataclasses.replace(session_registry.LaunchInfo.of(session), followup_prompts=("先行追送", "続行"))

        prepare_resume(manager, session)

        response = await manager.send_message(session.session_id, "続行")
        assert response["delivery"] == "reply_started"
        assert response["label"] == label
        if prepare_resume is _expire_launched_session:
            assert response["previous_result"]["agent_message"] == "前のターン"
        else:
            assert "previous_result" not in response
        writer.flush()

        resumed = manager.sessions[session.session_id]
        assert resumed is not session
        assert resumed.model_output_observed and not resumed.current_turn_output_observed
        assert {name: getattr(resumed, name) for name in expected_launch} == expected_launch
        projected = json.loads(writer.path.read_text(encoding="utf-8"))["sessions"]
        entry = next(item for item in projected if item["session_id"] == session.session_id)
        assert {name: entry[name] for name in expected_launch} == expected_launch
        shown = await manager_conversation.show(manager, session.session_id)
        assert (shown["label"], shown["prompt"]) == (label, expected_launch["prompt"])
        assert "task_role" not in shown
        resume_info = session_registry.resolve(session.session_id).resume_info
        assert resume_info is not None
        assert session_registry.LaunchInfo.of(resumed) == expected_info
        assert resume_info.launch_info == expected_info

        _complete(resumed, message="再開後のターン")
        writer.flush()
        assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "root-session"}, state_root=tmp_path) == 0
        result = json.loads(capsys.readouterr().out)
        assert (result["session_id"], result["label"], result["status"]) == (
            session.session_id,
            label,
            "completed",
        )
        if label.endswith("reader-fit-review"):
            assert "`reader-fit-review.parent.md`「受領」" in result["next_action"]
            assert "レビューイーの採否と修正" not in result["next_action"]
        else:
            assert result_projection.REVIEW_RESULT_NEXT_ACTION in result["next_action"]
        await manager.close()


@pytest.mark.asyncio
async def test_resume_from_legacy_registry_record_without_launch_info(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    async with _resume_test_manager(monkeypatch, tmp_path) as (manager, _):
        legacy_registry.publish(
            "legacy-session",
            state=legacy_registry.PublicationState.RESULT_COMPLETED,
            engine="claude",
            cwd=str(tmp_path),
            turn_seq=2,
        )

        manager_conversation.adopt(manager, "legacy-session")
        assert await manager.send_message("legacy-session", "続行") == {"delivery": "reply_started", "label": ""}

        resumed = manager.sessions["legacy-session"]
        assert (resumed.label, resumed.prompt) == ("", "")
        await manager.close()


@pytest.mark.asyncio
async def test_owner_gone_resume_delivers_both_messages(tmp_path: pathlib.Path) -> None:
    writer = legacy_status_files.StatusFile(
        {},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    async with legacy_status_files.serving(writer) as manager:
        backend = ConcurrentOwnerGoneBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        writer.flush()
        session = state.SessionState("claude-owner-gone", str(tmp_path), engine="claude", turn_seq=4)
        _complete(session, message="旧結果")
        manager.sessions[session.session_id] = session
        backend.owner_gone_session = session
        writer.flush()

        responses = await asyncio.gather(
            manager.send_message(session.session_id, "先行指示", timeout=1),
            manager.send_message(session.session_id, "後続指示", timeout=1),
        )

        assert {response["delivery"] for response in responses} == {"reply_started", "steered"}
        assert manager.sessions[session.session_id].turn_seq == 5
        await manager.close()


@pytest.mark.asyncio
async def test_output_observed_during_resume_survives_launch_info_restore(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    class BackendWithEarlyOutput(FakeBackend):
        async def resume(self, *args: Any, **kwargs: Any) -> state.SessionState:
            resumed = await super().resume(*args, **kwargs)
            resumed.observe_model_output()
            resumed.touch()
            return resumed

    async with _resume_test_manager(monkeypatch, tmp_path) as (manager, _writer):
        backend = BackendWithEarlyOutput(manager.sessions, "agy")
        install_backend(manager, "agy", backend)
        previous = state.SessionState("early-resume-output", str(tmp_path), engine="agy")
        _complete(previous, message="")
        _expire_launched_session(manager, previous)

        delivery = await manager.send_message(previous.session_id, "続けて")
        assert delivery["delivery"] == "reply_started"
        resumed = manager.sessions[previous.session_id]
        assert not previous.model_output_observed and resumed.current_turn_output_observed
        assert resumed.model_output_observed
