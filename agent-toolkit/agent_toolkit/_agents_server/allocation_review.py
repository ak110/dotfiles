from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import caller_credentials, retained_results, runner_client, service_transport, turn_state
from agent_toolkit._agents_server.service_start_requests import StartRequests
from agent_toolkit._common import agents_db, atomic_file, delegated_session, runtime_environment, storage_locations
lazy from agent_toolkit._atk import config_resolution, usage_control, usage_materials
lazy from agent_toolkit._common import usage_forecast, usage_observation, usage_settings

_ROLE = "allocation-review"
_CHECK_ROLE = "allocation-reset-check"
_CHECKED_NAME = "allocation-reset-check.json"
_COMPLETED = "判断を保存せずに終了（completed）"
_LOG = logging.getLogger(__name__)
_REJECTION_LIMIT = 2000
type Dispatch = Callable[[Any, CallToolRequestParams], Awaitable[Any]]


def _auto_review_enabled() -> bool:
    """要求の呼出元に、期間配分の自動見直しを起動してよいかを返す。  pyfltr: allow-comment

    保存先を隔離した呼出元（`AGENT_TOOLKIT_STORAGE_ROOT`）では、検証の要求にない自動の担当で
    実ユーザーの利用枠を使わないよう既定で無効とし、明示指定がある時だけ有効にする。
    管理サービス自身の環境は、起動時に`AGENT_TOOLKIT_`で始まる名前が除かれるため判定に使わない。
    """
    environment = runtime_environment.environment()
    if environment.get(storage_locations.STORAGE_ROOT_ENV):
        return environment.get(storage_locations.ALLOW_ISOLATED_ALLOCATION_REVIEW_ENV) == "1"
    return True


def on_start(starts: StartRequests, dispatch: Dispatch) -> Callable[[str | None], None]:
    def schedule(role: str | None) -> None:
        if role and Path(role).name.removesuffix(".subagent.md") in (_ROLE, _CHECK_ROLE):
            return
        if not _auto_review_enabled():
            return
        # 要求IDは頼まれた担当のIDになるため、見直しの担当へ渡さない。  # pyfltr: allow-comment
        context = contextvars.copy_context()
        context.run(runner_client.REQUEST_ID.set, None)
        task = asyncio.create_task(_review(starts.process, dispatch), context=context)
        starts.tasks.add(task)
        task.add_done_callback(starts.tasks.discard)

    return schedule


def _begin(process: str) -> bool:
    store = usage_control.local_store()
    if not usage_control.review_due():
        return False
    review = store.automatic_review()
    now = store.now()
    if review.failures > 0 and not review.stopped_on and (review.retry_after is None or now >= review.retry_after):
        usage_materials.refresh_review_inputs()
        if not usage_control.review_due():
            return False
    snapshot = store.snapshot()
    return store.begin_review(usage_control.review_inputs(snapshot), process, service_transport.process_alive, snapshot)


def _reset_choice() -> tuple[str, float, bool] | None:
    """今のCodexアカウントの今の週窓と、リセット権を温存するか。  pyfltr: allow-comment

    自動使用を許可していない、在庫が0、週窓を観測していない時は、確かめる判断が無いため`None`を返す。
    """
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
    """保存済みの判断の版。判断が無ければ0。  pyfltr: allow-comment"""
    saved = usage_control.local_store().snapshot().last_decision
    return saved.revision if saved is not None else 0


def _confirmed(before: tuple[str, float, bool], reviewed: int) -> tuple[str, float, bool] | None:
    """確認担当が確かめ終えた選択を返す。確かめた事実が無ければ`None`。  pyfltr: allow-comment

    確認担当は判断を保つ時も直す時も保存し直すため、見直しが保存した版の後の保存を確かめた事実とする。
    自動の見直しは同じ管理サービスで1つずつ進むため、確認中に保存しうるのは手動のclaimとcommitだけで、その保存とは区別しない。
    確認中に週窓かアカウントが変わった時は、確かめた判断の週窓と今の週窓が違うため記録しない。
    """
    if _revision() <= reviewed:
        return None
    after = _reset_choice()
    if after is None or after[0] != before[0] or not usage_forecast.same_window(after[1], before[1]):
        return None
    return after


def _checked_path() -> Path:
    return usage_observation.state_dir() / _CHECKED_NAME


def _checked() -> tuple[str, float, bool] | None:
    """確認担当が最後に確かめ終えた、アカウント・週窓・温存の選択。  pyfltr: allow-comment"""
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


def _finish(process: str, reason: str, session_id: str | None) -> None:
    store = usage_control.local_store()
    store.finish_review(process, usage_control.review_inputs(store.snapshot()), reason, session_id)


async def _review(process: str, dispatch: Dispatch) -> None:
    """期間配分を見直させ、保存された判断のリセット権の選択を必要なら確かめさせる。  pyfltr: allow-comment

    確かめるのはこの見直しが保存した判断だけにする。
    保存しなかった見直しの後に確認担当が保存し直すと、前の判断を新しい週窓の確認済みにし、見直しの失敗も成功と数えるためである。
    """
    try:
        if not await asyncio.to_thread(_begin, process):
            return
        reason = "見直し中に管理サービスが停止"
        session_id = None
        try:
            before = await asyncio.to_thread(_revision)
            result = await _run(dispatch)
            reason, session_id = result.reason, result.session_id
            reviewed = await asyncio.to_thread(_revision)
            if reviewed > before:
                await result.discard(dispatch)
            elif result.detail:
                reason = f"{reason}: {result.detail}"
            choice = await asyncio.to_thread(_reset_choice)
            if reviewed > before and choice is not None and not _same_choice(choice, await asyncio.to_thread(_checked)):
                await _check(dispatch, choice, reviewed)
        except Exception as error:  # noqa: BLE001 -- 元の委譲の成否から切り離し、機密を含み得る例外の本文は保存しない
            reason = f"見直しの起動または終了確認に失敗（{type(error).__name__}）"
        finally:
            await asyncio.to_thread(_finish, process, reason, session_id)
    except Exception:  # noqa: BLE001 -- 配分の記録障害を委譲の処理に伝播させない
        _LOG.exception("期間配分の見直しの状態を記録できません")


async def _check(dispatch: Dispatch, before: tuple[str, float, bool], reviewed: int) -> None:
    """リセット権を使うか温存するかの判断を、別の会話で確かめさせる。  pyfltr: allow-comment

    権利は上限に届くと見直しを待たずに使われて戻らず、誤って温存すればCodexが回復まで止まる。
    そのため、週窓ごとの最初の判断と、温存の選択が変わった判断を確かめる。
    確かめ終えた選択を記録し、確認担当の訂正で選択が変わっても重ねて起動しない。
    確かめられなければ記録せず、元の判断のまま進めて次の見直しで確かめ直す。
    """
    result = await _run(dispatch, _CHECK_ROLE)
    reason = result.reason
    if reason != _COMPLETED:
        _LOG.warning("リセット権の判断を確かめられませんでした: %s", reason)
        return
    confirmed = await asyncio.to_thread(_confirmed, before, reviewed)
    if confirmed is None:
        _LOG.warning("リセット権の判断の確認が保存されなかったか、確認中に週窓かアカウントが変わりました")
        return
    await asyncio.to_thread(_record_checked, confirmed)
    await result.discard(dispatch)


@dataclasses.dataclass(frozen=True)
class _Result:
    reason: str
    owner: runtime_environment.CallerContext | None = None
    session_id: str | None = None
    detail: str | None = None

    async def discard(self, dispatch: Dispatch) -> None:
        if self.reason != _COMPLETED or self.owner is None or not self.session_id:
            return
        try:
            with runtime_environment.bind(self.owner):
                result = await dispatch(None, CallToolRequestParams(name="stop", arguments={"session_id": self.session_id}))
            if not isinstance(result, CallToolResult) or result.is_error:
                _LOG.warning("判断を保存した担当の破棄が拒否されました: %s", self.session_id)
        except Exception as error:  # noqa: BLE001 -- 破棄に失敗しても判断は有効で、保持期限に回収される
            _LOG.warning("担当を破棄できません: %s (%s)", self.session_id, type(error).__name__)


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
    # pyfltr: allow-comment 元の会話の完了通知・自動再開・停止対象に見直しを混ぜない。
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
    request = CallToolRequestParams(
        name="start",
        arguments={
            "cwd": str(caller.cwd),
            "subagent_md_path": role,
        },
    )
    owner = dataclasses.replace(caller, environment=environment, connection_id=None, host_process=None)
    with runtime_environment.bind(owner):
        while True:
            result = await dispatch(None, request)
            if not isinstance(result, CallToolResult) or result.is_error:
                return _Result(f"見直しの{request.name}要求が拒否された{_rejection(result)}")
            details = result.structured_content or {}
            if details.get("status") in turn_state.TERMINAL_STATUSES:
                session_id = details.get("session_id")
                detail = await asyncio.to_thread(_completion_detail, owner_root_id, session_id, details)
                return _Result(f"判断を保存せずに終了（{details['status']}）", owner, session_id, detail)
            request = CallToolRequestParams(name="show", arguments={"session_id": details["session_id"]})
            await asyncio.sleep(5)


def _rejection(result: Any) -> str:
    """拒否の診断本文（除外した候補とその理由）を失敗の理由へ添える。  pyfltr: allow-comment"""
    if not isinstance(result, CallToolResult):
        return ""
    text = " ".join(" ".join(item.text.split()) for item in result.content if isinstance(item, TextContent)).strip()
    return f": {text[:_REJECTION_LIMIT]}" if text else ""
