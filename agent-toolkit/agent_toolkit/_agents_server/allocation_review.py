from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from agent_toolkit._agents_server import (
    allocation_trigger,
    caller_credentials,
    logging_config,
    retained_results,
    service_transport,
    session_errors,
    turn_state,
)
from agent_toolkit._agents_server.operation_results import OperationRequest, OperationResult
from agent_toolkit._common import (
    agents_db,
    delegated_session,
    diagnostic_redaction,
    inherited_venv,
    runtime_environment,
    state_paths,
)
lazy from agent_toolkit._agents_server import direct, runner_client
lazy from agent_toolkit._atk import usage_control, usage_materials, usage_review
lazy from agent_toolkit._common import usage_allocation, usage_forecast

_ROLE, _CHECK_ROLE = allocation_trigger.ROLES
_COMPLETED = "判断を保存せずに終了（completed）"
_LOG = logging.getLogger(__name__)
_REJECTION_LIMIT = 2000
_WAIT_SECONDS = 30 * 60
type Dispatch = Callable[[OperationRequest], Awaitable[OperationResult]]


def _begin(process: str) -> usage_allocation.ReviewState | None:
    store = usage_control.local_store()
    materials = usage_materials.review_materials(usage_materials.synchronize(store))
    return store.begin_review(materials, process, service_transport.process_alive)


def _revision() -> int:
    saved = usage_control.local_store().snapshot().last_decision
    return saved.revision if saved is not None else 0


def _confirmed(before: tuple[str, float, bool], reviewed: int) -> tuple[str, float, bool] | None:
    if _revision() <= reviewed:
        return None
    after = usage_review.reset_choice()
    if after is None or after[0] != before[0] or not usage_forecast.same_window(after[1], before[1]):
        return None
    return after


def _finish(process: str, failure: str | None, session_id: str | None) -> None:
    if failure is not None:
        _LOG.warning(
            "期間配分の見直しが判断を保存しませんでした: %s（会話: %s）",
            diagnostic_redaction.diagnostic_excerpt(failure),
            session_id or "なし",
        )
    usage_control.local_store().finish_review(process, failure, session_id)


async def _review(process: str, dispatch: Dispatch) -> None:
    at = time.time()
    try:
        previous = await asyncio.to_thread(_begin, process)
    except Exception as error:  # noqa: BLE001 -- 元の委譲は続ける
        await asyncio.to_thread(allocation_trigger.record_start_failure, error, at)
        _LOG.exception("期間配分の見直しを開始できません")
        return
    try:
        if previous is None:
            return
        reason: str | None = "見直しのプロセスが途中で停止"
        session_id = None
        try:
            result = await _run(dispatch)
            reason, session_id = result.reason, result.session_id
            reviewed = await asyncio.to_thread(_revision)
            saved = (await asyncio.to_thread(usage_control.local_store().review_state)).saved
            if saved:
                reason = None
            elif result.detail:
                reason = f"{reason}: {result.detail}"
            choice = await asyncio.to_thread(usage_review.reset_choice)
            if (
                saved
                and choice is not None
                and not usage_review.same_choice(choice, await asyncio.to_thread(usage_review.checked))
            ):
                await asyncio.to_thread(usage_control.local_store().checking, process, (choice[0], choice[1]))
                await _check(dispatch, choice, reviewed, process)
        except _Full:
            # 頼み直す会話がないため、次に担当を始める時の見直しへ回す。 pyfltr: allow-comment(判断の理由)
            reason = None
            await asyncio.to_thread(usage_control.local_store().withdraw_review, process, previous)
        except Exception as error:  # noqa: BLE001 -- 元の委譲の成否から切り離し、機密を含み得る例外の本文は保存しない
            if reason is None:
                await asyncio.to_thread(
                    usage_control.local_store().check_failed, process, f"確認できません（{type(error).__name__}）", None
                )
            else:
                reason = f"見直しの起動または終了確認に失敗（{type(error).__name__}）"
        finally:
            await asyncio.to_thread(_finish, process, reason, session_id)
    except Exception:  # noqa: BLE001 -- 配分の記録障害を委譲の処理に伝播させない
        _LOG.exception("期間配分の見直しの状態を記録できません")


async def _check(dispatch: Dispatch, before: tuple[str, float, bool], reviewed: int, process: str) -> None:
    """権利は上限に届くと見直しを待たずに使われて戻らず、誤って温存すればCodexが回復まで止まる。
    pyfltr: allow-comment(判断の理由)
    """
    result = await _run(dispatch, _CHECK_ROLE)
    reason = result.reason
    if reason != _COMPLETED:
        await asyncio.to_thread(usage_control.local_store().check_failed, process, reason, result.session_id)
        _LOG.warning(
            "リセット権の判断を確かめられませんでした: %s（会話: %s、詳細: %s）",
            reason,
            result.session_id or "なし",
            diagnostic_redaction.diagnostic_excerpt(result.detail or "なし"),
        )
        return
    confirmed = await asyncio.to_thread(_confirmed, before, reviewed)
    if confirmed is None:
        await asyncio.to_thread(
            usage_control.local_store().check_failed, process, "確認結果を保存できません", result.session_id
        )
        _LOG.warning(
            "リセット権の判断の確認が保存されなかったか、確認中に週窓かアカウントが変わりました（会話: %s）",
            result.session_id or "なし",
        )
        return
    await asyncio.to_thread(usage_review.record_checked, confirmed)


class _Full(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class _Result:
    reason: str
    session_id: str | None = None
    detail: str | None = None


async def _discard(dispatch: Dispatch, session_id: str, *, interrupt: bool = False) -> None:
    try:
        request = (
            OperationRequest("kill", {"session_id": session_id, "stop": True})
            if interrupt
            else OperationRequest("stop", {"session_id": session_id})
        )
        result = await dispatch(request)
        if result.is_error:
            _LOG.warning("期間配分の担当の破棄が拒否されました: %s", session_id)
    except Exception as error:  # noqa: BLE001 -- 破棄に失敗しても見直しの成否は変わらず、保持期間の後に消える
        _LOG.warning("期間配分の担当を破棄できません: %s (%s)", session_id, type(error).__name__)


def _extract_failure_detail(text: str) -> str | None:
    prefixes = ("続行できない区分:", "続行できない理由:", "結果:", "根拠:")
    picked = [
        " ".join(line.split()) for line in text.splitlines() if any(line.strip().startswith(prefix) for prefix in prefixes)
    ]
    summary = " / ".join(picked) if picked else " ".join(text.split())
    return summary[:_REJECTION_LIMIT] or None


def _completion_detail(owner_root_id: str, session_id: str | None, details: Mapping[str, Any]) -> str | None:
    for key in ("result", "agent_message"):
        if isinstance(raw := details.get(key), str) and raw.strip():
            return _extract_failure_detail(raw)
    if isinstance(err := details.get("error"), str) and err.strip():
        return _extract_failure_detail(err)
    if isinstance(err, Mapping) and err:
        return json.dumps(dict(err), ensure_ascii=False)[:_REJECTION_LIMIT]
    if session_id is not None and agents_db.is_agent_id(session_id):
        with agents_db.connect() as connection:
            results = [row for row in agents_db.pending_reports(connection, [session_id]) if row["kind"] == "result"]
        return _extract_failure_detail(json.loads(results[-1]["body"]).get("agent_message") or "") if results else None
    if not session_id or not retained_results.valid_session_id(session_id):
        return None
    try:
        queued, _ = retained_results.peek_result(owner_root_id, session_id, "root.json")
    except OSError, ValueError:
        return None
    if queued is not None and isinstance(msg := queued.payload.get("agent_message"), str) and msg.strip():
        return _extract_failure_detail(msg)
    return None


async def _run(dispatch: Dispatch, role: str = _ROLE) -> _Result:
    caller = runtime_environment.current()
    assert caller is not None
    environment = await asyncio.to_thread(caller_credentials.without_agent, caller.environment)
    for key in (
        "CLAUDE_CODE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "AGENT_TOOLKIT_STATUS_HOST_SESSION",
        delegated_session.OWNER_SESSION_ENV,
        delegated_session.DELEGATED_SESSION_ENV,
        delegated_session.LAUNCH_KIND_ENV,
        delegated_session.HANDOFF_PATH_ENV,
        delegated_session.RERUN_CALLER,
    ):
        environment.pop(key, None)
    owner_root_id = str(uuid.uuid4())
    environment["CODEX_THREAD_ID"] = owner_root_id
    owner = dataclasses.replace(caller, environment=environment, connection_id=None, host_process=None)
    with runtime_environment.bind(owner):
        directory = state_paths.state_dir() / "allocation-review"
        await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
        started = await dispatch(OperationRequest("start", {"cwd": str(directory), "role": role}))
        if started.error is not None:
            if isinstance(pending := (started.value or {}).get("pending_start_id"), str):
                await _discard(dispatch, pending, interrupt=True)
                return _Result("担当の起動待ちが時間切れ", pending)
            if session_errors.refused_full(started.value):
                raise _Full
            return _Result(f"見直しの起動が拒否された: {' '.join(started.error.split())[:_REJECTION_LIMIT]}")
        details = started.value or {}
        session_id = details["session_id"]
        wait = asyncio.timeout(_WAIT_SECONDS)
        try:
            async with wait:
                while details.get("status") not in turn_state.TERMINAL_STATUSES:
                    await asyncio.sleep(5)
                    details = await asyncio.to_thread(runner_client.shown, session_id)
        except TimeoutError:
            if not wait.expired():
                raise
            await _discard(dispatch, session_id, interrupt=True)
            return _Result("担当の完了待ちが時間切れ", session_id)
        detail = await asyncio.to_thread(_completion_detail, owner_root_id, session_id, details)
        await _discard(dispatch, session_id)
        return _Result(f"判断を保存せずに終了（{details['status']}）", session_id, detail)


async def _main(caller: runtime_environment.CallerContext) -> None:
    tools = direct.Operations(caller)
    try:
        with runtime_environment.bind(caller):
            await _review(service_transport.process_identity(os.getpid()), tools.call)
    finally:
        await tools.close()


def main() -> int:
    logging_config.configure_logging()
    inherited_venv.strip_inherited_venv(os.environ)
    settings = os.environ.pop(allocation_trigger.PARENT_SETTINGS_ENV, None)
    asyncio.run(_main(runtime_environment.CallerContext(dict(os.environ), Path(sys.argv[1]), parent_settings=settings)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
