"""`_agents_server/manager.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import asyncio
import pathlib
from typing import TYPE_CHECKING, Any, assert_type

import pytest

from agent_toolkit._agents_server import launch_admission, manager_types, service_turns, session_errors, state
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.antigravity_acp import AutoModeRejected
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    OutputObservedBackend,
    _actionable_message,
    _complete,
    _install_backend,
    _manager_with_fake,
)
from agent_toolkit._testing.helpers import delivery_payload

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_start_resolves_codex_family_from_existing_backend_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(
        _atk_config,
        "parse_unresolved_model_candidates",
        lambda _model_type, **_kwargs: [("codex", "sol", "medium")],
    )
    async with _manager_with_fake("codex") as (manager, backend):
        result = await manager.start("execute", "調査", str(tmp_path))
        assert_type(result, manager_types.Started)

        assert result["status"] == "running"
        assert backend.start_calls == [("gpt-6-sol", "medium", "delegate")]


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_start_rejects_unknown_model_type_before_backend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(
            _atk_config,
            "parse_unresolved_model_candidates",
            lambda model_type, **_kwargs: (
                [("codex", model_type, "medium")]
                if model_type in {"plan", "execute"}
                else (_ for _ in ()).throw(ValueError("unknown model_type: unknown (available: plan)"))
            ),
        )
        with pytest.raises(ValueError, match="available: plan"):
            await manager.start("unknown", "調査", str(tmp_path))
        assert not backend.start_calls


@pytest.mark.asyncio
async def test_start_is_listed_as_starting_until_backend_initialization_finishes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    async with _manager_with_fake("codex") as (manager, backend):
        original_start = backend.start
        registered = asyncio.Event()
        finish_initialization = asyncio.Event()

        async def blocked_start(*args: Any, **kwargs: Any) -> state.SessionState:
            session = await original_start(*args, **kwargs)
            session.status = "starting"
            session.touch()
            registered.set()
            await finish_initialization.wait()
            return session

        monkeypatch.setattr(backend, "start", blocked_start)
        start_task = asyncio.create_task(manager.start("execute", "調査", str(tmp_path)))
        await registered.wait()

        listed = (await manager.list_sessions())["sessions"]
        assert [(item["session_id"], item["status"]) for item in listed] == [("codex-session", "starting")]
        assert (await manager.show_session("codex-session"))["status"] == "starting"

        finish_initialization.set()
        response = await start_task
        assert response["status"] == "running"
        assert (await manager.show_session("codex-session"))["status"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["confirmed", "ambiguous", "unconfirmed", "registration_failed"])
async def test_publication_bypasses_only_post_delivery_start_observation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, delivery: str
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    gate = service_turns.TurnGate("old", {"generation": "old", "epoch": 1})
    observing, model_output = asyncio.Event(), asyncio.Event()
    async with _manager_with_fake("codex") as (manager, backend):
        original_start = backend.start
        original_save = manager._save_started_session

        async def start(*args: Any, **kwargs: Any) -> state.SessionState:
            session = await original_start(*args, **kwargs)
            if delivery in {"confirmed", "registration_failed"}:
                session.record_turn_started("running-turn")
            elif delivery == "ambiguous":
                session.record_turn_ambiguous()
            return session

        async def save(session: state.SessionState) -> list[dict[str, str]]:
            warnings = await original_save(session)
            return [{"scope": "registration", "message": "失敗"}] if delivery == "registration_failed" else warnings

        async def observe(_session: state.SessionState) -> None:
            observing.set()
            await model_output.wait()

        async def start_publicly() -> manager_types.Started:
            async with gate.admit(new_turn=True):
                return await manager.start("execute", "調査", str(tmp_path))

        monkeypatch.setattr(backend, "start", start)
        monkeypatch.setattr(manager, "_save_started_session", save)
        monkeypatch.setattr(manager, "_await_start_outcome", observe)
        async with asyncio.TaskGroup() as tasks:
            starting = tasks.create_task(start_publicly())
            await observing.wait()
            preparation = tasks.create_task(gate.freeze("update"))
            try:
                if delivery == "confirmed":
                    await asyncio.wait_for(asyncio.shield(preparation), timeout=2.0)
                    assert not model_output.is_set()
                    assert (await starting)["status"] == "running"
                    assert not manager.sessions["codex-session"].turn_completed
                    await gate.observe_current({"generation": "new", "epoch": 2})
                    async with gate.admit(new_turn=False, session_id="codex-session"):
                        assert (await manager.show_session("codex-session"))["status"] == "running"
                    with pytest.raises(service_turns.MoveRequired):
                        async with gate.admit(new_turn=True):
                            pytest.fail("旧世代で起動した")
                else:
                    await asyncio.sleep(0)
                    assert not preparation.done() and not starting.done()
            finally:
                model_output.set()
            await preparation
            await starting


@pytest.mark.asyncio
async def test_start_does_not_advance_candidate_when_backend_start_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("codex", "first", "high"), ("codex", "second", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("codex") as (manager, backend):
        original_start = backend.start
        calls: list[tuple[str | None, str | None]] = []

        async def fail_first_start(
            prompt: str,
            cwd: str,
            model: str | None,
            effort: str | None,
            **kwargs: Any,
        ) -> state.SessionState:
            calls.append((model, effort))
            if model == "first":
                raise RuntimeError("backend unavailable")
            return await original_start(prompt, cwd, model, effort, **kwargs)

        monkeypatch.setattr(backend, "start", fail_first_start)
        with pytest.raises(RuntimeError, match="backend unavailable"):
            await manager.start("plan", "調査", str(tmp_path))

        assert calls == [("first", "high")]


@pytest.mark.asyncio
@pytest.mark.parametrize("before_creation", [True, False])
async def test_start_marks_only_failures_before_a_delegate_can_be_created(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    before_creation: bool,
) -> None:
    """候補の準備で抜けた例外だけに作成前の印を付け、backendの起動後の例外には付けない。  pyfltr: allow-comment"""
    monkeypatch.setattr(
        _atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: [("codex", "first", "high")]
    )
    async with _manager_with_fake("codex") as (manager, backend):

        async def reject_reserve(_model_type: str, *, direct: bool = False) -> None:
            raise ValueError("Codexの利用可能な接続がありません")

        async def fail_start(*_args: Any, **_kwargs: Any) -> state.SessionState:
            raise RuntimeError("backend unavailable")

        if before_creation:
            monkeypatch.setattr(launch_admission.codex_weekly_reserve, "check_start", reject_reserve)
        else:
            monkeypatch.setattr(backend, "start", fail_start)
        with pytest.raises((ValueError, RuntimeError)) as caught:
            await manager.start("plan", "調査", str(tmp_path))

    evidence = session_errors.start_not_created_evidence(caught.value)
    assert evidence == (("candidate_preparation", "ValueError") if before_creation else None)


@pytest.mark.asyncio
async def test_start_retries_same_candidate_when_initialization_times_out(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """初期化の上限超過では次候補へ進めず、同じ候補の再試行で起動を返す。"""
    candidates = [("codex", "first", "high"), ("codex", "second", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("codex") as (manager, backend):
        original_start = backend.start
        calls: list[str | None] = []

        async def timeout_first_start(
            prompt: str,
            cwd: str,
            model: str | None,
            effort: str | None,
            **kwargs: Any,
        ) -> state.SessionState:
            calls.append(model)
            if len(calls) == 1:
                raise session_errors.SessionInitializationTimeoutError("initialization timed out")
            return await original_start(prompt, cwd, model, effort, **kwargs)

        monkeypatch.setattr(backend, "start", timeout_first_start)

        response = await manager.start("plan", "調査", str(tmp_path))

        assert calls == ["first", "first"]
        assert response["model"] == "first"
        assert response["session_id"] in manager.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidates",
    [None, [("unknown-engine", "model", "high")], []],
    ids=["unknown-model-type", "unsupported-engine", "no-candidates"],
)
async def test_start_rejects_unusable_model_type_with_accepted_format(
    candidates: list[tuple[str, str, str]] | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    if candidates is not None:
        monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("codex") as (manager, backend):
        with pytest.raises(ValueError) as raised:
            await manager.start("not-a-model-type", "調査", str(tmp_path))

        next_action = _actionable_message(raised.value).split(NEXT_ACTION_PREFIX, 1)[1]
        assert "<claude|codex|agy>:<model>[/<effort>]" in next_action
        assert "atk config get" in next_action
        assert not backend.start_calls


@pytest.mark.asyncio
async def test_start_reports_diagnostics_when_every_candidate_failure_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("agy", "first", "high"), ("agy", "second", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("agy") as (manager, backend):

        async def failing_start(*_args: Any, **_kwargs: Any) -> state.SessionState:
            raise RuntimeError("agy CLI failed")

        monkeypatch.setattr(backend, "start", failing_start)

        with pytest.raises(RuntimeError, match="no available model candidates") as raised:
            await manager.start("plan", "調査", str(tmp_path))

        next_action = _actionable_message(raised.value).split(NEXT_ACTION_PREFIX, 1)[1]
        assert "起動診断を確認" in next_action
        assert "`excluded`" in next_action
        assert all(f"agy:{model}/high" in next_action for model in ("first", "second"))
        assert "待" not in next_action


_AUTO_MODE_REASON = "Antigravity ACP session/set_config_option failed (-32602): Auto mode is not available"


@pytest.mark.asyncio
async def test_start_does_not_suggest_reissuing_after_auto_mode_rejection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("agy", "gemini-4-hydrogen", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("agy") as (manager, backend):

        async def rejecting_start(*_args: Any, **_kwargs: Any) -> state.SessionState:
            raise AutoModeRejected(_AUTO_MODE_REASON)

        monkeypatch.setattr(backend, "start", rejecting_start)

        with pytest.raises(RuntimeError, match="no available model candidates") as raised:
            await manager.start("write", "原稿を直す", str(tmp_path))

        assert "Auto mode is not available" in str(raised.value)
        next_action = _actionable_message(raised.value).split(NEXT_ACTION_PREFIX, 1)[1]
        assert next_action.startswith("agy:gemini-4-hydrogen/medium: ")
        assert "同じ入力で起動し直さない" in next_action
        assert "下書き" in next_action
        assert "`write_model`" in next_action
        assert "同じ工程名で起動し直す" not in next_action


@pytest.mark.asyncio
async def test_start_moves_to_next_candidate_after_auto_mode_rejection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("agy", "rejected", "medium"), ("agy", "accepted", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("agy") as (manager, backend):
        original_start = backend.start

        async def start_rejecting_first(prompt: str, cwd: str, model: str | None = None, *args: Any, **kwargs: Any) -> Any:
            if model == "rejected":
                raise AutoModeRejected(_AUTO_MODE_REASON)
            return await original_start(prompt, cwd, model, *args, **kwargs)

        monkeypatch.setattr(backend, "start", start_rejecting_first)

        result = await manager.start("write", "原稿を直す", str(tmp_path))

        assert result["status"] == "running"
        assert [call[0] for call in backend.start_calls] == ["accepted"]
        excluded = result["excluded_candidates"]
        assert any("Auto mode is not available" in str(item) for item in excluded)


@pytest.mark.asyncio
async def test_start_raises_when_every_initialization_attempt_times_out(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("codex", "first", "high"), ("codex", "second", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    monkeypatch.setattr(state, "SESSION_INITIALIZATION_ATTEMPTS", 3)
    async with _manager_with_fake("codex") as (manager, backend):
        calls: list[str | None] = []

        async def always_timeout(
            _prompt: str,
            _cwd: str,
            model: str | None,
            _effort: str | None,
            **_kwargs: Any,
        ) -> state.SessionState:
            calls.append(model)
            raise session_errors.SessionInitializationTimeoutError(f"diagnostic-{len(calls)}")

        monkeypatch.setattr(backend, "start", always_timeout)

        with pytest.raises(session_errors.SessionInitializationTimeoutError, match="timed out on every attempt") as exc_info:
            await manager.start("plan", "調査", str(tmp_path))

        assert calls == ["first", "first", "first"]
        assert "attempt=1: diagnostic-1" in str(exc_info.value)
        assert "attempt=2: diagnostic-2" in str(exc_info.value)
        assert "attempt=3: diagnostic-3" in str(exc_info.value)
        assert not manager.sessions


@pytest.mark.asyncio
async def test_start_returns_running_once_model_output_is_observed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(
        _atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: [("codex", "only", "high")]
    )
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 30.0)
    async with server_manager.AgentsServerManager() as manager:
        backend = OutputObservedBackend(manager.sessions, "codex", manager._condition)
        _install_backend(manager, "codex", backend)

        response = await manager.start("plan", "調査", str(tmp_path))
        await asyncio.gather(*backend.pending)

        assert response["status"] == "running"
        assert backend.start_calls == [("only", "high", "delegate")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("invalid", "message"),
    [("prompt", "prompt must be a non-empty string"), ("cwd", "cwd is not an existing directory")],
)
async def test_start_rejects_candidate_independent_input_before_any_backend(
    invalid: str,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("codex", "first", "high"), ("codex", "second", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("codex") as (manager, backend):
        with pytest.raises(ValueError, match=message):
            await manager.start(
                "plan",
                "" if invalid == "prompt" else "調査",
                str(tmp_path) if invalid == "prompt" else str(tmp_path / "missing"),
            )
        assert not backend.start_calls


@pytest.mark.asyncio
async def test_start_explore_selects_default_chores_fast_route(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(
        _atk_config,
        "parse_unresolved_model_candidates",
        lambda model_type, **_kwargs: [("codex", model_type, "medium")],
    )
    async with _manager_with_fake("codex") as (manager, backend):
        explored = await manager.start_explore("探索", str(tmp_path))
        assert explored["model_type"] == "chores_fast"
        assert backend.start_calls[-1] == ("chores_fast", "medium", "explore")


@pytest.mark.asyncio
async def test_explore_uses_first_available_agy_candidate(tmp_path: pathlib.Path) -> None:
    """探索でも通常の候補順でAntigravityを開始する。"""
    async with _manager_with_fake("claude") as (manager, claude):
        agy = FakeBackend(manager.sessions, "agy")
        _install_backend(manager, "agy", agy)
        result = await manager.start(
            "agy:gemini-3.8-flash/medium,claude:opus[1m]/medium", "探索", str(tmp_path), launch_kind="explore"
        )
        assert agy.start_calls == [("gemini-3.8-flash", "medium", "explore")]
        assert not claude.start_calls
        assert result["engine"] == "agy"
        assert "excluded_candidates" not in result
        await manager.close()


@pytest.mark.asyncio
async def test_start_shell_runs_command_on_the_chores_fast_route(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(
        _atk_config,
        "parse_unresolved_model_candidates",
        lambda model_type, **_kwargs: [("codex", model_type, "medium")],
    )
    async with _manager_with_fake("codex") as (manager, backend):
        started = await manager.start_shell("make test", str(tmp_path), "終了状態と警告だけ")
        assert started["model_type"] == "chores_fast"
        assert backend.start_calls[-1] == ("chores_fast", "medium", "shell")
        session = manager.sessions[started["session_id"]]
        assert session.launch_kind == "shell"
        assert delivery_payload(backend.prompts[0]) == session.prompt
        _complete(session, message="終了コード0")

        observed = await manager.wait()
        assert observed["status"] == "completed"
        assert observed["agent_message"] == "終了コード0"


@pytest.mark.asyncio
async def test_start_shell_rejects_empty_command_and_summary_policy(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        with pytest.raises(ValueError, match="command must be a non-empty string"):
            await manager.start_shell("   ", str(tmp_path), "終了状態だけ")
        with pytest.raises(ValueError, match="summary_policy must be a non-empty string"):
            await manager.start_shell("make test", str(tmp_path), "")
        assert not backend.start_calls


# test-copy-contract: 初期化の試行予算と可用性待機の合計が、ホストの背景移行期限より短いことを守る。
def test_initialization_failure_resolves_before_host_moves_call_to_background() -> None:
    """初期化の失敗は、ホストが呼び出しをバックグラウンドタスクへ移す閾値より前に確定する。

    この関係が成立しなくなると、委譲元は`start`の失敗を受け取らないまま待機へ進む。
    上限値を0などへ置換せずに、現行の定数どうしの関係だけを判定する。
    """
    failure_path = state.SESSION_INITIALIZATION_TIMEOUT * state.SESSION_INITIALIZATION_ATTEMPTS
    assert failure_path + server_manager.START_AVAILABILITY_TIMEOUT < state.HOST_BACKGROUND_THRESHOLD_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("second", [True, False])
@pytest.mark.parametrize("prior", [True, False])
async def test_async_initialization_requires_evidence_for_every_attempt(tmp_path, monkeypatch, first, second, prior):
    import uuid

    from mcp.types import CallToolRequestParams

    from agent_toolkit._agents_server import service_start_requests

    failed = first and second and not prior
    candidates = [("claude", "sonnet", "high")]
    if prior:
        candidates.insert(0, ("agy", "gemini-3.8-flash", "medium"))
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *a, **kw: candidates)
    monkeypatch.setattr(state, "SESSION_INITIALIZATION_ATTEMPTS", 2)
    monkeypatch.setattr(service_start_requests, "process_alive", lambda process: True)
    requests = service_start_requests.StartRequests(tmp_path, "process")
    request_id = str(uuid.uuid4())
    arguments = {"cwd": str(tmp_path), "mode": "explore", "prompt": "調査"}
    submit = CallToolRequestParams(name="start_submit", arguments={"request_id": request_id, "arguments": arguments})
    query = CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
    evidence = [first, second]
    async with _manager_with_fake("claude") as (manager, backend):
        if prior:
            agy = FakeBackend(manager.sessions, "agy")
            _install_backend(manager, "agy", agy)

            async def lost_response(*args, **kwargs):
                raise RuntimeError("応答喪失")

            monkeypatch.setattr(agy, "start", lost_response)

        async def timeout(*args, **kwargs):
            error = session_errors.SessionInitializationTimeoutError("初期化待ち")
            error.uncreated = evidence.pop(0)
            raise error

        async def start(_params):
            return await manager.start("plan", "調査", str(tmp_path))

        monkeypatch.setattr(backend, "start", timeout)
        try:
            await requests.call("owner", submit, start)
            await asyncio.gather(*requests.tasks)
            result = (await requests.call("owner", query, start)).structured_content
            assert result == (await requests.call("owner", query, start)).structured_content
            assert not evidence
            assert result["request_status"] == ("failed" if failed else "unknown")
            assert ("担当を作成していない" in result["next_action"]) == failed
            assert ("新しい要求ID" in result["next_action"]) == failed
            assert ("backend_initialization" in result["diagnostics"][0]) == failed
            assert all(f"attempt={i}" in result["diagnostics"][0] for i in (1, 2))
        finally:
            await requests.close()


if TYPE_CHECKING:

    def _start_contract(started: manager_types.Started) -> None:
        started["status"] = "running"
        started["status"] = "unknown"  # ty: ignore[invalid-assignment]
        del started["session_id"]  # ty: ignore[invalid-argument-type]
        manager_types.AdmittedTicket(pid=1, host_session_id=None, admitted_at=0.0)
        manager_types.AdmittedTicket(pid=1, host_session_id=None)  # ty: ignore[missing-typed-dict-key]
