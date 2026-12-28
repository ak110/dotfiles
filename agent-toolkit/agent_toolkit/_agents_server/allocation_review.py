from __future__ import annotations

import asyncio
import dataclasses
import datetime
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
    agents_generation_index,
    atomic_file,
    delegated_session,
    diagnostic_redaction,
    inherited_venv,
    runtime_environment,
)
lazy from agent_toolkit._agents_server import direct, runner_client
lazy from agent_toolkit._atk import config_resolution, usage_control, usage_materials
lazy from agent_toolkit._common import usage_allocation, usage_forecast, usage_observation, usage_settings

_ROLE, _CHECK_ROLE = allocation_trigger.ROLES
_CHECKED_NAME = "allocation-reset-check.json"
_COMPLETED = "判断を保存せずに終了（completed）"
_LOG = logging.getLogger(__name__)
_REJECTION_LIMIT = 2000
type Dispatch = Callable[[OperationRequest], Awaitable[OperationResult]]


def _begin(process: str) -> usage_allocation.ReviewState | None:
    store = usage_control.local_store()
    materials = usage_materials.review_materials(usage_materials.synchronize(store))
    return store.begin_review(materials, process, service_transport.process_alive)


def _reset_choice() -> tuple[str, float, bool] | None:
    account = config_resolution.current_account("codex")
    if account is None or not config_resolution.codex_auto_reset_enabled():
        return None
    count = usage_settings.read_metadata("codex").get("reset_available_count")
    if isinstance(count, int | float) and not isinstance(count, bool) and count <= 0:
        return None
    identity = account.removeprefix("codex:")
    end = usage_materials.codex_weekly_end(identity)
    if end is None:
        return None
    return identity, end, usage_control.reset_held(identity, end)


def _same_choice(first: tuple[str, float, bool] | None, second: tuple[str, float, bool] | None) -> bool:
    return (
        first is not None
        and second is not None
        and first[0] == second[0]
        and first[2] == second[2]
        and usage_forecast.same_window(first[1], second[1])
    )


def _revision() -> int:
    saved = usage_control.local_store().snapshot().last_decision
    return saved.revision if saved is not None else 0


def _confirmed(before: tuple[str, float, bool], reviewed: int) -> tuple[str, float, bool] | None:
    if _revision() <= reviewed:
        return None
    after = _reset_choice()
    if after is None or after[0] != before[0] or not usage_forecast.same_window(after[1], before[1]):
        return None
    return after


def _checked_path() -> Path:
    return usage_observation.state_dir() / _CHECKED_NAME


def _checked() -> tuple[str, float, bool] | None:
    try:
        saved = json.loads(_checked_path().read_text(encoding="utf-8"))
        return str(saved["account"]), float(saved["window_end"]), bool(saved["held"])
    except OSError, ValueError, KeyError, TypeError:
        return None


def _record_checked(choice: tuple[str, float, bool] | None) -> None:
    if choice is None:
        return
    account, window_end, held = choice
    try:
        atomic_file.atomic_write(_checked_path(), json.dumps({"account": account, "window_end": window_end, "held": held}))
    except OSError as error:
        _LOG.warning("リセット権の判断の確認を記録できません: %s", type(error).__name__)


def outstanding() -> list[tuple[float, str]]:
    store = usage_control.local_store()
    state = store.review_state().observed(agents_generation_index.generation_process_alive)
    issues = []
    if failed := state.failure:
        status = "見直し中" if state.process else "解決待ち"
        issues.append((failed.at, f"利用枠の配分を保存できません。{failed.reason}（{status}）"))
    if state.reset_window and (state.process is None or state.reset_failure or not state.saved):
        account, end = state.reset_window
        choice = _reset_choice()
        if (
            choice
            and choice[0] == account
            and usage_forecast.same_window(choice[1], end)
            and not _same_choice(choice, _checked())
        ):
            saved = store.snapshot().last_decision
            if saved:
                failed = state.reset_failure
                reason = failed.reason if failed else "確認済みの記録がありません"
                status = "見直し中" if state.process else "解決待ち"
                issues.append(
                    (failed.at if failed else saved.updated_at, f"リセット権の判断が未確認です。{reason}（{status}）")
                )
    return issues


def display_issues() -> list[str]:
    try:
        return [
            f"{datetime.datetime.fromtimestamp(at).astimezone():%Y-%m-%d %H:%M %Z}　{message}" for at, message in outstanding()
        ]
    except Exception as error:  # noqa: BLE001 -- 配分の記録障害で通常担当の表示を止めない
        return [f"利用枠の配分の状態を取得できません（{type(error).__name__}）"]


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
            before = await asyncio.to_thread(_revision)
            result = await _run(dispatch)
            reason, session_id = result.reason, result.session_id
            reviewed = await asyncio.to_thread(_revision)
            if reviewed > before:
                reason = None
            elif result.detail:
                reason = f"{reason}: {result.detail}"
            choice = await asyncio.to_thread(_reset_choice)
            if reviewed > before and choice is not None and not _same_choice(choice, await asyncio.to_thread(_checked)):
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
    await asyncio.to_thread(_record_checked, confirmed)


class _Full(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class _Result:
    reason: str
    session_id: str | None = None
    detail: str | None = None


async def _discard(dispatch: Dispatch, session_id: str) -> None:
    try:
        result = await dispatch(OperationRequest("stop", {"session_id": session_id}))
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
        started = await dispatch(OperationRequest("start", {"cwd": str(caller.cwd), "role": role}))
        if started.error is not None:
            if session_errors.refused_full(started.value):
                raise _Full
            return _Result(f"見直しの起動が拒否された: {' '.join(started.error.split())[:_REJECTION_LIMIT]}")
        details = started.value or {}
        session_id = details["session_id"]
        while details.get("status") not in turn_state.TERMINAL_STATUSES:
            await asyncio.sleep(5)
            details = await asyncio.to_thread(runner_client.shown, session_id)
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
