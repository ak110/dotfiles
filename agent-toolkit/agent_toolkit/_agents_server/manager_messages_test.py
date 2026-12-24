"""`_agents_server/manager.py`の振る舞いを検証する。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import pathlib

import pytest

# テストでは共有状態とバックエンドの内部境界も直接検証する。
from agent_toolkit._agents_server import launch_requests, plugin_root, result_projection, result_types, state, subagent_contract
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import review_table
from agent_toolkit._common import codex_models, delivery_class, session_registry, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository, legacy_registry, manager_conversation, review_bodies
from agent_toolkit._testing.agents_server_support import (
    BlockingContinuationClaudeClient,
    FailedResumeBackend,
    FakeBackend,
    _actionable_message,
    _assert_no_forbidden_keys,
    _complete,
    _manager_with_fake,
    claude_manager,
    install_backend,
)
from agent_toolkit._testing.review_table_support import repair_decision

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase",
    [
        "active",
        "completed",
        "expired",
        "registry",
        "registry-explicit",
        "explicit",
        "unchanged",
        "old-model",
        "registry-old-model",
        "effort-changed",
        "registry-effort-changed",
        "old-effort",
    ],
)
async def test_role_reply_after_role_model_change(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, phase: str) -> None:
    role = task_documents.find_role_document(plugin_root.SERVER_PLUGIN_ROOT, "publication.subagent.md")
    assert role is not None
    allowed = phase in {"registry-explicit", "explicit", "unchanged", "effort-changed", "registry-effort-changed"}
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_CHORES_MODEL",
        "codex:configured/high,claude:sonnet/medium"
        if allowed
        else ("claude:sonnet/high" if phase == "old-effort" else "codex:configured/high"),
    )
    async with _manager_with_fake("claude") as (manager, backend):
        session = state.SessionState(
            "thread-1", str(tmp_path), engine="claude", model_type="orchestrate", model="sonnet", effort="medium"
        )
        original = role.read_text(encoding="utf-8").replace("model_type: chores", "model_type: orchestrate", 1)
        declaration = task_documents.read_declaration(role, original)
        assert isinstance(declaration, task_documents.TaskDocumentDeclaration)
        assert declaration.model_type == "orchestrate"
        whole = tmp_path / "whole.md"
        whole.write_text("# 全体作業契約\n", encoding="utf-8")
        _, generated, _, _ = launch_requests.task_document_request(
            str(role),
            {"bump種別": "bump不要", "引き継ぎ記録先": str(tmp_path / "handoff.md")},
            whole_contract_path=str(whole),
        )
        session.prompt = launch_requests.with_launcher_record(
            generated.replace("model_type: chores", "model_type: orchestrate", 1),
            {"session_id": "launcher"},
        )
        if phase == "registry-explicit":
            session.model_type = "execute"
        if phase != "active":
            _complete(session, message="直前の結果")
        if phase == "explicit":
            session.explicit_role_model = True
        if phase in {"effort-changed", "registry-effort-changed"}:
            session.effort = "high"
            session.effort_history = (("2026-11-27T00:00:00Z", "medium", "high", "launcher"),)
        if phase in {"unchanged", "old-model", "registry-old-model", "effort-changed", "registry-effort-changed", "old-effort"}:
            session.model_type = "chores"
            session.explicit_role_model = False
        if phase.startswith("registry"):
            legacy_registry.publish(
                session.session_id,
                state=legacy_registry.PublicationState.RESULT_COMPLETED,
                cwd=session.cwd,
                engine=session.engine,
                model=session.model,
                effort=session.effort,
                model_type=session.model_type,
                launch_info=session_registry.LaunchInfo.of(session),
            )
            manager_conversation.adopt(manager, session.session_id)
        elif phase == "expired":
            manager.expired_sessions[session.session_id] = state.SessionResumeState.from_session(session)
        else:
            manager.sessions[session.session_id] = session

        if phase == "active" or allowed:
            result = await manager.send_message(session.session_id, "続行")
            assert result["delivery"] == ("steered" if phase == "active" else "reply_started")
            if phase.startswith("registry"):
                assert backend.resume_calls == [session.session_id]
            else:
                assert backend.send_calls == 1
        else:
            diagnostic = (
                "現行の工程choresの候補に含まれない"
                if phase.endswith("old-model") or phase == "old-effort"
                else "orchestrate.*chores"
            )
            with pytest.raises(ActionableError, match=diagnostic) as exc:
                await manager.send_message(session.session_id, "続行")

            assert "handoff_from" in exc.value.next_action
            assert backend.send_calls == 0
            assert not backend.resume_calls


@pytest.mark.parametrize("broken", ["codex:astra/medium", "codex:sol/xhigh"])
@pytest.mark.parametrize("matching_first", [False, True])
def test_available_role_candidate_survives_other_catalog_failure(monkeypatch, tmp_path, broken, matching_first):
    active = "codex:sol/medium"
    candidates = [active, broken] if matching_first else [broken, active]
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", ",".join(candidates))
    monkeypatch.setattr(
        codex_models,
        "list_models",
        lambda **_: [{"model": "gpt-6.2-sol", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}],
    )
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", model="gpt-6.2-sol", effort="medium")
    assert launch_requests._configured_role_contains(session, "execute")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", broken)
    with pytest.raises(ValueError, match="系列|effort"):
        launch_requests._configured_role_contains(session, "execute")


@pytest.mark.asyncio
async def test_send_message_continues_when_selected_candidate_remains(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    current = [("codex", "first", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: current)
    async with _manager_with_fake("codex") as (manager, backend):
        response = await manager.start("plan", "調査", str(tmp_path))
        session_id = response["session_id"]
        current[:] = [("codex", "replacement", "high"), ("codex", "first", "high")]

        result = await manager.send_message(session_id, "続行")

        assert result["delivery"] == "steered"
        assert session_id in manager.sessions
        assert backend.send_calls == 1


@pytest.mark.asyncio
async def test_send_message_continues_without_model_type(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = await backend.start("調査", str(tmp_path), "direct", "high")

        result = await manager.send_message(session.session_id, "続行")

        assert result["delivery"] == "steered"
        assert backend.send_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("updated", [[("claude", "replacement", "medium")], []])
async def test_send_message_continues_after_candidates_change(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    updated: list[tuple[str, str, str]],
) -> None:
    current = [("codex", "first", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: current)
    async with _manager_with_fake("codex") as (manager, backend):
        response = await manager.start("plan", "調査", str(tmp_path))
        session_id = response["session_id"]
        current[:] = updated

        result = await manager.send_message(session_id, "続行")

        assert result["delivery"] == "steered"
        assert session_id in manager.sessions
        assert backend.send_calls == 1


@pytest.mark.asyncio
async def test_send_message_rejects_active_interrupt_without_backend_call(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        session.interrupt_requested = True
        manager.sessions[session.session_id] = session

        with pytest.raises(ValueError, match="session is being interrupted: thread-1") as raised:
            await manager.send_message(session.session_id, "追加指示")

        assert "atk agents wait" in _actionable_message(raised.value)

        assert backend.send_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude"])
@pytest.mark.parametrize("delivery", ["reply_started", "reply_failed", "reply_ambiguous"])
async def test_send_message_terminal_session_returns_previous_result_without_internal_fields(
    engine: str,
    delivery: str,
    tmp_path: pathlib.Path,
) -> None:
    async with _manager_with_fake(engine, delivery) as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine=engine)
        _complete(session, message="直前の結果")
        manager.sessions[session.session_id] = session
        response = await manager.send_message(session.session_id, "続行")
        assert response["delivery"] == delivery
        assert response["previous_result"] == {
            "status": "completed",
            "agent_message": "直前の結果",
        }
        _assert_no_forbidden_keys(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude"])
@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("pr-body-review", "レビューイーの採否と修正"),
        ("lane-01-reader-fit-review", "reader-fit-review.parent.md"),
        ("explore-pyfltr", None),
    ],
)
async def test_send_message_previous_result_guides_review_findings(
    engine: str, label: str, expected: str | None, tmp_path: pathlib.Path
) -> None:
    async with _manager_with_fake(engine, "reply_started") as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine=engine, label=label)
        _complete(session, message="指摘1件")
        manager.sessions[session.session_id] = session

        response = await manager.send_message(session.session_id, "再レビュー")

        previous = response["previous_result"]
        if expected is None:
            assert "next_action" not in previous
        else:
            assert expected in previous["next_action"]
            if expected == "reader-fit-review.parent.md":
                assert "レビューイーの採否と修正" not in previous["next_action"]
            else:
                assert previous["next_action"] == result_projection.REVIEW_RESULT_NEXT_ACTION


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "expected"),
    [("lane-01-exec-review", "レビューイーの採否と修正"), ("lane-01-reader-fit-review", "reader-fit-review.parent.md")],
)
async def test_stopped_review_session_previous_result_guides_review_findings(
    label: str, expected: str, tmp_path: pathlib.Path
) -> None:
    resume_state = state.SessionResumeState(
        session_id="stopped-review",
        cwd=str(tmp_path),
        model="model",
        effort="medium",
        engine="codex",
        status="completed",
        agent_message="指摘1件",
        finalized_at="2026-10-01T00:00:00+00:00",
        label=label,
    )

    response = server_manager.AgentsServerManager._stopped_result_response(resume_state)

    assert response is not None
    assert expected in response["next_action"]
    if expected == "reader-fit-review.parent.md":
        assert "レビューイーの採否と修正" not in response["next_action"]
    else:
        assert response["next_action"] == result_projection.REVIEW_RESULT_NEXT_ACTION


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude"])
@pytest.mark.parametrize("label", ["add-wi", "lane-01-exec-review", "lane-01-reader-fit-review"])
@pytest.mark.parametrize("status", ["completed", "failed", "interrupted"])
async def test_send_message_previous_and_stopped_results_relay_improvements(
    engine: str, label: str, status: result_types.ResumeStatus, tmp_path: pathlib.Path
) -> None:
    async with _manager_with_fake(engine, "reply_started") as (manager, _):
        message = "完了\n  気付いた改善点: 再読した\n気付いた改善点: 反復した"
        session = state.SessionState("thread-1", str(tmp_path), engine=engine, label=label)
        _complete(session, message=message)
        session.status = status
        manager.sessions[session.session_id] = session
        stopped = state.SessionResumeState.from_session(session)

        response = await manager.send_message(session.session_id, "続行")
        previous = response["previous_result"]
        stopped_result = server_manager.AgentsServerManager._stopped_result_response(stopped)

        assert previous == stopped_result
        assert previous["agent_message"] == message
        action = previous["next_action"]
        assert action.count(result_projection.improvement_result_next_action()) == 1
        assert (result_projection.REVIEW_RESULT_NEXT_ACTION in action) is (
            status == "completed" and label == "lane-01-exec-review"
        )
        assert (result_projection.READER_FIT_REVIEW_RESULT_NEXT_ACTION in action) is (
            status == "completed" and label == "lane-01-reader-fit-review"
        )


@pytest.mark.asyncio
async def test_send_message_omits_previous_result_after_wait_returned_result(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        _complete(session, message="回収済み結果")
        manager.sessions[session.session_id] = session

        assert (await manager_conversation.wait(manager))["agent_message"] == "回収済み結果"
        response = await manager.send_message(session.session_id, "続行")

        assert "previous_result" not in response


@pytest.mark.asyncio
async def test_send_message_omits_previous_result_after_kill_returned_result(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        _complete(session, message="回収済み結果")
        manager.sessions[session.session_id] = session

        assert (await manager.kill(session.session_id, timeout=0))["agent_message"] == "回収済み結果"
        response = await manager.send_message(session.session_id, "続行")

        assert "previous_result" not in response


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude"])
async def test_send_message_keeps_previous_result_for_unwaited_second_turn(
    engine: str,
    tmp_path: pathlib.Path,
) -> None:
    async with _manager_with_fake(engine) as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine=engine)
        _complete(session, message="結果A")
        manager.sessions[session.session_id] = session

        await manager_conversation.wait(manager)
        first = await manager.send_message(session.session_id, "1回目")
        assert "previous_result" not in first

        _complete(session, message="結果B")
        second = await manager.send_message(session.session_id, "2回目")
        assert second["previous_result"]["agent_message"] == "結果B"


@pytest.mark.asyncio
async def test_send_message_keeps_previous_result_after_wait_without_result(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        manager.sessions[session.session_id] = session

        assert "agent_message" not in await manager_conversation.wait(manager, once=True)
        _complete(session, message="未回収結果")
        response = await manager.send_message(session.session_id, "続行")

        assert response["previous_result"]["agent_message"] == "未回収結果"


@pytest.mark.asyncio
async def test_send_message_keeps_previous_result_after_started_turn_fails(tmp_path: pathlib.Path) -> None:
    """配送後に実行失敗したturnの結果を、次の追送のprevious_resultから回収できる。"""
    async with server_manager.AgentsServerManager() as manager:
        backend = FailedResumeBackend(manager.sessions, "codex")
        install_backend(manager, "codex", backend)
        session_id = "thread-1"
        manager.expired_sessions[session_id] = state.SessionResumeState(
            session_id=session_id,
            cwd=str(tmp_path),
            model=None,
            effort=None,
            engine="codex",
        )

        first = await manager.send_message(session_id, "1回目")
        assert first == {"delivery": "reply_started", "label": ""}

        second = await manager.send_message(session_id, "2回目")
        assert second["previous_result"]["agent_message"] == "reply失敗結果"


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude"])
@pytest.mark.parametrize(
    ("delivery", "expected_progress"),
    [("reply_started", ""), ("reply_ambiguous", ""), ("reply_failed", "直前の進捗")],
)
async def test_reply_resets_progress_only_after_delivery_is_accepted(
    engine: str,
    delivery: str,
    expected_progress: str,
    tmp_path: pathlib.Path,
) -> None:
    """reply失敗時は直前の進捗を保持し、replyが開始済みか開始の成否が曖昧な場合だけ破棄する。"""
    async with _manager_with_fake(engine, delivery) as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine=engine)
        session.set_progress("直前の進捗")
        _complete(session)
        manager.sessions[session.session_id] = session

        response = await manager.send_message(session.session_id, "続行")

        assert response["delivery"] == delivery
        assert session.progress == expected_progress


@pytest.mark.asyncio
async def test_send_message_steered_response_has_no_previous_result(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        session.turn_id = "turn-1"
        manager.sessions[session.session_id] = session
        response = await manager.send_message(session.session_id, "追加指示")
        assert response == {"delivery": "steered", "label": ""}


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_send_message_timeout_reports_undetermined_delivery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    client = BlockingContinuationClaudeClient()
    async with claude_manager(monkeypatch, client) as (manager, backend):
        session = await backend.start("調査", str(tmp_path))
        await asyncio.wait_for(client.message_waiting.wait(), timeout=_SEND_HANG_GUARD)

        with monkeypatch.context() as delayed:
            expire = _expire_send_timeout_when(delayed, client.query_started)
            try:
                with pytest.raises(
                    TimeoutError, match="send_message timed out: claude-blocking; delivery is undetermined"
                ) as raised:
                    await manager.send_message(
                        session.session_id, "継続", timeout=_SEND_HANG_GUARD, contract_changes={"目的": "変更後"}
                    )
            finally:
                expire.cancel()
        assert "atk agents wait" in _actionable_message(raised.value)
        assert "`show`" in _actionable_message(raised.value)
        assert "未配送と確かめられた場合だけ" in _actionable_message(raised.value)


_SEND_HANG_GUARD = 30.0


def _expire_send_timeout_when(delayed: pytest.MonkeyPatch, started: asyncio.Event) -> asyncio.Task[None]:
    """送信の開始を観測した時点で期限を今へ縮め、送信前の枠の待ちに依らず送信中の時間切れを起こす。  pyfltr: allow-comment"""
    scopes: list[asyncio.Timeout] = []
    original_timeout = asyncio.timeout

    def recording_timeout(delay: float | None) -> asyncio.Timeout:
        scope = original_timeout(delay)
        if delay == _SEND_HANG_GUARD:
            scopes.append(scope)
        return scope

    async def expire_when_started() -> None:
        await started.wait()
        scopes[-1].reschedule(asyncio.get_running_loop().time())

    delayed.setattr(asyncio, "timeout", recording_timeout)
    return asyncio.get_running_loop().create_task(expire_when_started())


def _expire_send_timeout_after_delivery(delayed: pytest.MonkeyPatch, backend: FakeBackend) -> None:
    """送信の後で`send_message`の期限を今へ縮め、実時間に頼らず送信後の時間切れを起こす。  pyfltr: allow-comment"""
    scopes: list[asyncio.Timeout] = []
    original_timeout = asyncio.timeout

    def recording_timeout(delay: float | None) -> asyncio.Timeout:
        scope = original_timeout(delay)
        if delay == _SEND_HANG_GUARD:
            scopes.append(scope)
        return scope

    async def expire_after_send(*_args: object) -> None:
        if backend.send_calls:
            scopes[-1].reschedule(asyncio.get_running_loop().time())
            await asyncio.Event().wait()

    delayed.setattr(asyncio, "timeout", recording_timeout)
    delayed.setattr(subagent_contract, "record_followup", expire_after_send)


@pytest.mark.asyncio
async def test_send_message_timeout_after_delivery_returns_confirmed_outcome(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        predecessor = state.SessionState("thread-delivered", str(tmp_path), engine="codex", label="続き")
        predecessor.turn_id = "turn-1"
        manager.sessions[predecessor.session_id] = predecessor

        with monkeypatch.context() as delayed:
            _expire_send_timeout_after_delivery(delayed, backend)
            response = await manager.send_message(
                predecessor.session_id, "継続", timeout=_SEND_HANG_GUARD, contract_changes={"目的": "変更後"}
            )
        assert response["delivery"] == "steered" and backend.send_calls == 1
        assert response["warnings"][0]["scope"] == "post-delivery"


@pytest.mark.asyncio
async def test_send_message_timeout_does_not_confirm_ambiguous_delivery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _manager_with_fake("codex", "reply_ambiguous") as (manager, backend):
        predecessor = state.SessionState("ambiguous-delivery", str(tmp_path), engine="codex")
        _complete(predecessor)
        manager.sessions[predecessor.session_id] = predecessor

        with monkeypatch.context() as delayed:
            _expire_send_timeout_after_delivery(delayed, backend)
            with pytest.raises(TimeoutError, match="delivery is undetermined") as raised:
                await manager.send_message(
                    predecessor.session_id, "継続", timeout=_SEND_HANG_GUARD, contract_changes={"目的": "変更後"}
                )
        assert backend.send_calls == 1
        message = _actionable_message(raised.value)
        assert "配送結果は確定" not in message
        assert "`show`" in message and "未配送と確かめられた場合だけ" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_send_message_includes_stopped_previous_result_regardless_of_deadline(
    expired: bool,
    tmp_path: pathlib.Path,
) -> None:
    """資源を放した後の再開は未回収であれば期限後も直前結果を返す。  pyfltr: allow-comment"""
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState(f"stopped-send-{expired}", str(tmp_path), engine="codex")
        _complete(session, message="直前結果")
        manager.sessions[session.session_id] = session
        await manager_conversation.release(manager, session.session_id)
        if expired:
            manager.expired_sessions[session.session_id] = dataclasses.replace(
                manager.expired_sessions[session.session_id],
                retention_deadline=asyncio.get_running_loop().time() - 1,
            )

        response = await manager.send_message(session.session_id, "再開")

        assert response["previous_result"]["agent_message"] == "直前結果"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "rejected"),
    [
        ("plan", True),
        ("plans", True),
        ("ci-short", True),
        ("ci-long", True),
        ("ci-full", True),
        ("ci-new", True),
        ("ci-new-answered", False),
        ("ci-dual", True),
        ("ci-unresolved", True),
        ("ci-refname", True),
        ("ci-missing", False),
        ("ci-answered", False),
        ("old-round", False),
        ("own-record", False),
        ("other-track", False),
        ("answered", False),
        ("missing", False),
        ("direct", False),
    ],
)
async def test_rereview_delivery_waits_for_previous_findings(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str, rejected: bool
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    plan = tmp_path / "first plan.md"
    second = tmp_path / "second plan.md"
    role = launch_requests.resolve_task_document_path("exec-review")
    plan.write_text("# 計画\n", encoding="utf-8")
    second.write_text("# 計画\n", encoding="utf-8")
    inputs = f"レビュー基準: 計画\n計画: {plan}"
    table = plan.with_suffix(".exec-review.tsv")
    cwd = tmp_path
    config = tmp_path / ".claude"
    if case == "plans":
        inputs = f"レビュー基準: 計画\n計画: {json.dumps([str(plan), str(second)])}"
    elif case.startswith("ci-") or case == "direct":
        new_directory = case in {"ci-new", "ci-new-answered", "ci-dual"}
        if new_directory:
            config = tmp_path / "custom-claude"
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
        plans = config / ("wi-processing-lists" if new_directory else "plans")
        plans.mkdir(parents=True, exist_ok=True)
        if case.startswith("ci-"):
            cwd = git_repository.init_repository(tmp_path / "repo", commit_message="対象の基点")
            full = git_repository.git_output(cwd, "rev-parse", "HEAD")
            short = git_repository.git_output(cwd, "rev-parse", "--short=7", "HEAD")
            supplied = {"ci-long": full[: len(short) + 1], "ci-full": full, "ci-unresolved": "0" * len(full)}.get(case, short)
            if case == "ci-refname":
                supplied = "0" * 7
                git_repository.run_git(cwd, "branch", supplied)
            inputs = f"レビュー基準: CI記録\nCI記録: 修正結果\n修正系列の開始時のHEAD: {supplied}"
            table = plans / f"ci-{short}.exec-review.tsv"
            if case == "ci-dual":
                old_table = config / "plans" / table.name
                review_table.init(old_table)
        else:
            inputs = "レビュー基準: WI\nWI記録: 20261127-120000-001.md\n開始時のHEAD: abc1234"
            table = plans / "wi-abc1234-20261127-120000-001.exec-review.tsv"
    invalid_oid = case in {"ci-unresolved", "ci-refname"}
    if case not in {"missing", "ci-missing"} and not invalid_oid:
        review_table.init(table)
        issue_round = "1" if case == "old-round" else "2"
        track = "independent" if case == "other-track" else "exec-review"
        location = "担当の記録: 受入結果" if case == "own-record" else "module.py:10"
        review_table.add(table, issue_round, track, location, "指摘", "詳細" if case == "own-record" else "")
        if case in {"answered", "ci-answered", "ci-new-answered", "old-round"}:
            if case == "old-round":
                review_table.add(table, "2", "exec-review", "module.py:11", "指摘")
            row_id = 2 if case == "old-round" else 1
            review_table.record_decision(table, row_id, repair_decision("不採用", scope="通常利用での実害"))
            review_table.respond(
                table,
                "2",
                "exec-review",
                "module.py:11" if case == "old-round" else location,
                "指摘",
                "",
                review_bodies.reason_body("契約と一致する"),
            )
    prompt = f"`{role}`の手順を実行せよ\n入力:\n{inputs}\n"
    async with _manager_with_fake("codex") as (manager, backend):
        session = await backend.start(prompt, str(cwd), "direct", "high")
        session.prompt = prompt
        if rejected:
            if invalid_oid:
                expected = "解決できないため再レビューは未配送"
            elif case == "ci-dual":
                expected = "同名の作業中のCI対応レビュー指摘管理表"
            else:
                expected = "未応答"
            with pytest.raises(ActionableError, match=expected) as error:
                await manager.send_message(session.session_id, instruction="再レビューせよ", extra_params={"round": "3"})
            if expected != "同名の作業中のCI対応レビュー指摘管理表":
                # pyfltr: allow-comment 未応答の指摘は表を整えれば同じ内容を送れる。解決できない対象HEADは入力の不備。
                resendable = expected == "未応答"
                assert delivery_class.classify(error.value) == (
                    delivery_class.RESENDABLE if resendable else delivery_class.REJECTED
                )
            if not invalid_oid:
                assert str(table) in error.value.message
                if case == "ci-dual":
                    assert str(config / "plans" / table.name) in error.value.message
                else:
                    assert "row-id 1" in error.value.message
                    assert "atk review-table" in error.value.message
            assert backend.send_calls == 0
        else:
            await manager.send_message(session.session_id, instruction="再レビューせよ", extra_params={"round": "3"})
            assert backend.send_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,has_table,answered,rejected",
    [
        ("前回の内容を再判定してください", True, False, True),
        ("ROUND 3の確認をお願いします", True, False, True),
        ("再レビューの依頼ではない\n前回の再確認に関する質問への回答", True, False, False),
        ("質問への回答です", True, False, False),
        ("再レビューしてください", True, True, False),
        ("再レビューしてください", False, False, False),
    ],
)
async def test_freeform_review_respects_unanswered_rows(tmp_path, text, has_table, answered, rejected):
    role = launch_requests.resolve_task_document_path("exec-review")
    plan = tmp_path / "plan.md"
    plan.touch()
    table = plan.with_suffix(".exec-review.tsv")
    if has_table:
        review_table.init(table)
        review_table.add(table, "2", "exec-review", "module.py:10", "指摘")
        if answered:
            review_table.record_decision(table, 1, repair_decision("不採用", scope="通常利用での実害"))
            review_table.respond(table, "2", "exec-review", "module.py:10", "指摘", "", review_bodies.reason_body("契約に一致"))
    prompt = f"`{role}`の手順を実行せよ\n入力:\n計画: {plan}\n"
    async with _manager_with_fake("codex") as (manager, backend):
        session = await backend.start(prompt, str(tmp_path), "direct", "high")
        session.prompt = prompt
        if rejected:
            with pytest.raises(ActionableError, match="未応答の指摘が1件") as error:
                await manager.send_message(session.session_id, prompt=text)
            assert delivery_class.classify(error.value) == delivery_class.RESENDABLE
            assert "row-id 1" in error.value.reason
            assert "round: 3" in error.value.next_action
            assert backend.send_calls == 0
        else:
            await manager.send_message(session.session_id, prompt=text)
            assert backend.send_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("instructed", [True, False])
@pytest.mark.parametrize("answered", [True, False])
async def test_freeform_launched_reviewer_receives_rereview(tmp_path, instructed, answered):
    role = launch_requests.resolve_task_document_path("exec-review")
    plan = tmp_path / "plan.md"
    plan.touch()
    table = plan.with_suffix(".exec-review.tsv")
    review_table.init(table)
    review_table.add(table, "2", "exec-review", "module.py:10", "指摘")
    if answered:
        review_table.record_decision(table, 1, repair_decision("不採用", scope="通常利用での実害"))
        review_table.respond(table, "2", "exec-review", "module.py:10", "指摘", "", review_bodies.reason_body("契約に一致"))
    prompt = (
        f"実行レビュー担当として、次の役割文書の手順を全文読んで実行せよ: {role}（週次枠の枯渇のため自由本文で起動している）\n"
        f"入力:\nレビュー基準: 計画\n計画: {plan}\n\n補足:\n- WIの原本は計画の付属記録にある\n- 差分の範囲を判定する\n"
        '<atk-auto source="agents-server" kind="work-contract">\n継続なら既存の引き継ぎ記録を読む。\n</atk-auto>\n'
    )
    async with _manager_with_fake("codex") as (manager, backend):
        session = await backend.start(prompt, str(tmp_path), "direct", "high")
        session.prompt = prompt

        async def send() -> None:
            if instructed:
                await manager.send_message(session.session_id, instruction="再レビューせよ", extra_params={"round": "3"})
            else:
                await manager.send_message(session.session_id, prompt="再レビューしてください")

        if answered:
            await send()
            assert backend.send_calls == 1
        else:
            with pytest.raises(ActionableError, match="未応答") as error:
                await send()
            assert "row-id 1" in error.value.message
            assert backend.send_calls == 0
