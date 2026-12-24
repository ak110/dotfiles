from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import datetime
import logging
import sqlite3
import time
from collections.abc import Iterable, Mapping
from typing import Any, Literal, NotRequired, TypedDict, cast

from agent_toolkit._agents_server import (
    api_credits,
    child_environment,
    configured_model,
    engine_types,
    result_contract,
    state_publication,
    turn_state,
)
from agent_toolkit._agents_server.result_projection import nonempty_error
from agent_toolkit._agents_server.state import SessionState, local_now
from agent_toolkit._atk import claude_connection, config_resolution, config_usage, usage_limit_policy
from agent_toolkit._common import (
    claude_usage_limit,
    connection_limit,
    payg_spending,
    quota_failure,
    usage_observation,
    usage_settings,
)

# Claude Code 2.1.291のBashツールの入力スキーマは背景実行の`timeout`を「default 1800000, max 7200000」と説明し、上限に
# 達したバックグラウンドタスクを止めて完了通知を送る。
# 本体の実装は環境変数による上限の引き上げも受け付けるため、この値は環境変数を設定しない場合の上限である。
# pyfltr: allow-comment(外部制約)
CLAUDE_BACKGROUND_BASH_MAX_SECONDS = 7200.0


# 保留が待つBashバックグラウンドタスクの完了通知は背景実行の上限以内に届くため、上限より短い期限は稼働中のバックグラウ
# ンドタスクを待つ保留を打ち切ってしまう。
# 完了通知の配送と再開turnの開始に要する時間の余裕を上限へ加える。 pyfltr: allow-comment(判断の理由)
AUTO_RESUME_DEADLINE_SECONDS = CLAUDE_BACKGROUND_BASH_MAX_SECONDS + 600.0


UNFINISHED_BACKGROUND_TASKS_KEY = "unfinishedBackgroundTasks"


UNOBSERVED_SESSIONS_KEY = "unobservedSessions"


# 直後の再送では過負荷が解けなかった観測があるため待機を置き、間隔を広げる。 pyfltr: allow-comment(判断の理由)
OVERLOAD_RESUME_DELAYS_SECONDS = (15.0, 30.0, 60.0)


OVERLOAD_ERROR_INFO = "serverOverloaded"


USAGE_LIMIT_ERROR_TYPE = turn_state.USAGE_LIMIT_ERROR_TYPE


WAITING_CHECK_SECONDS = 60.0
PAYG_CHECK_SECONDS = 300.0


PAYG_FAILED_CHECK_SECONDS = 1800.0


RECOVERY_CHECK_SECONDS = 300.0


RECOVERED_BELOW_PERCENT = 95.0
"""上限に達した枠が回復したとみなす使用率の境目。

拒否より先に始まった応答の通知は、拒否の後に99%などの値で届く。100%未満を回復とすると、待つ会話を起こしてまた拒否される。
枠のリセットでは使用率が0%の近くへ戻るため、解除予定が変わらない早いリセットもこの値で見分けられる。
pyfltr: allow-comment(判断の理由)
"""


@dataclasses.dataclass(frozen=True)
class HeldTurn:
    hold: turn_state.ResultHold
    turn_seq: int
    turn_id: str
    started_at: str
    codex_self_message_observed: bool

    @classmethod
    def capture(cls, session: SessionState) -> HeldTurn | None:
        return cls.of(session) if is_observation_preserving_reply(session) else None

    @classmethod
    def of(cls, session: SessionState) -> HeldTurn:
        assert session.hold is not None
        return cls(
            session.hold,
            session.turn_seq,
            session.turn_id,
            session.started_at,
            session.codex_self_message_observed,
        )

    def restore(self, session: SessionState) -> None:
        session.hold_result(self.hold)
        session.turn_seq = self.turn_seq
        session.turn_id = self.turn_id
        session.started_at = self.started_at
        session.codex_self_message_observed = self.codex_self_message_observed
        session.status = "running"
        session.turn_start = turn_state.TurnStart.UNSENT
        session.record_turn_completed()
        session.agent_message = self.hold.result["agent_message"]
        session.error = self.hold.result["error"]
        session.touch()


def cli_turn_may_continue(session: SessionState) -> bool:
    """CLIは`session_state_changed`の`idle`を、保留した結果の送出と背景エージェントの待機を終えて次のturnが発生しないと
    確定した時点で発行する（Claude Code 2.1.289のスキーマ記述「authoritative turn-over signal」）。
    turnの終了前にキューへ入った完了通知は、`ResultMessage`の後に`idle`を送らず次のturnを開始させるため、
    `ResultMessage`の受信時点の最新の報告は`running`のままとなる。 pyfltr: allow-comment(外部制約)
    """
    return session.cli_turn_state is not None and session.cli_turn_state != "idle"


def has_pending_auto_resume_targets(session: SessionState) -> bool:
    """自動再開が追跡する子session、Codexの子thread、Claude taskまたはCLIの次のturnが残るかを返す。

    Claude・Codex backendとMCP層は、開始、解除、再開の全条件で本述語だけを使う。
    追跡集合（`live_tasks`・`live_child_session_ids`）だけでは、Stop hookの実行中などturnの最終応答から
    `ResultMessage`までの間にバックグラウンドタスクが終わった場合を判別できない。その完了通知で集合は空になるが、
    CLIは`ResultMessage`の後に完了通知の再開turnを開始する。このためCLIのturn状態の報告も判定へ加える。
    一方、シェルのバックグラウンドタスクが動いている間もCLIは`idle`を報告するため、追跡集合も残す。
    観測したホストのバージョンと順序は`docs/development/audit-records-agents-server.md`
    「agent-toolkit/agent_toolkit/_agents_server/claude.py：結果の保留とturn状態の報告：2026年10月4日」にある。
    pyfltr: allow-comment(判断の理由)
    """
    return bool(
        session.live_tasks or session.live_child_session_ids or session.codex_live_subagent_thread_ids
    ) or cli_turn_may_continue(session)


def is_background_completion_wait(session: SessionState) -> bool:
    return isinstance(session.hold, turn_state.BackgroundWait)


def waits_only_for_children(session: SessionState) -> bool:
    """検査などほかのタスクが動くか、CLIが次のturnを始めうる間は偽を返す。
    CLIが最後に手を空けた後に届いた追送は、まだ読まれていない。
    止めると失われるため、読み終えるまで偽を返す。 pyfltr: allow-comment(判断の理由)
    """
    return (
        is_background_completion_wait(session)
        and bool(session.live_tasks or session.live_child_session_ids)
        and all(task.waits_for_children for task in session.live_tasks.values())
        and not cli_turn_may_continue(session)
        and session.cli_idle_followups == len(session.followup_prompts)
    )


def stopped_wait_notice(session: SessionState, reason: str) -> str:
    if not session.live_tasks:
        return ""
    outputs = "".join(f"- {path}\n" for path in sorted(session.agents_wait_background_outputs))
    return (
        f"{reason}ため、接続先を切り替えて同じ会話を再開した。起動した子は動き続けている。\n"
        "背景で動いていた`atk agents wait`は止まった。もう一度実行し、子の結果を受け取って続けてください。\n"
        + (f"前の待機の出力に受け取り済みの結果があれば、それも使ってください:\n{outputs}" if outputs else "")
    )


def is_observation_preserving_reply(session: SessionState) -> bool:
    return isinstance(session.hold, turn_state.BackgroundWait | turn_state.ResultContractWait)


def auto_resume_wait_deadline(session: SessionState) -> float | None:
    """子session・Codexの子thread・Claude背景エージェントの寿命にはBashの上限を適用できない。
    pyfltr: allow-comment(判断の理由)
    """
    if session.live_child_session_ids or session.codex_live_subagent_thread_ids:
        session.set_background_deadline(None)
        return None
    if any(task.task_type != "local_bash" for task in session.live_tasks.values()):
        session.set_background_deadline(None)
        return None
    if not session.live_tasks and cli_turn_may_continue(session):
        session.set_background_deadline(None)
        return None
    return session.auto_resume_deadline


def is_final_response_with_unobserved_children(session: SessionState) -> bool:
    result = session.pending_result
    return bool(
        result is not None
        and is_background_completion_wait(session)
        and result["status"] == "completed"
        and isinstance(message := result.get("agent_message"), str)
        and message.strip()
        and result_contract.wait_statement_target(message) is None
        and (session.live_child_session_ids or session.terminal_child_session_ids)
        and not session.live_tasks
        and not session.codex_live_subagent_thread_ids
        and not session.codex_terminal_subagent_thread_ids
        and not (session.codex_self_message_observed and not session.codex_self_message_repair_consumed)
    )


def finalize_pending_result(
    session: SessionState,
    *,
    touch: bool = True,
    keep_resume_chain: bool = False,
    unobserved_sessions: Iterable[str] = (),
) -> None:
    result = session.pending_result
    if result is None:
        raise RuntimeError("auto-resume wait has no pending result")
    final_response = is_final_response_with_unobserved_children(session)
    wait_statement = is_background_completion_wait(session) and result_contract.is_session_wait_statement(
        session, result.get("agent_message")
    )
    unfinished_tasks = set(session.live_tasks)
    unobserved = set(session.live_child_session_ids) | set(session.codex_live_subagent_thread_ids) | set(unobserved_sessions)
    if final_response:
        unobserved.update(session.terminal_child_session_ids)
        session.discard_child_completions(session.terminal_child_session_ids)
    session.clear_hold()
    if not keep_resume_chain:
        clear_overload_resume(session)
        clear_usage_limit_wait(session)
    session.live_child_session_ids.clear()
    if session.engine == "claude":
        for child in session.claude_child_completion_tokens.keys() - session.terminal_child_session_ids:
            del session.claude_child_completion_tokens[child]
    session.codex_live_subagent_thread_ids.clear()
    session.status = result["status"]
    session.agent_message = result["agent_message"]
    session.error = result["error"]
    session.record_turn_completed()
    if not keep_resume_chain and (unfinished_tasks or unobserved or wait_statement):
        _merge_error_identifiers(session, UNFINISHED_BACKGROUND_TASKS_KEY, unfinished_tasks)
        _merge_error_identifiers(session, UNOBSERVED_SESSIONS_KEY, unobserved)
        if not final_response:
            error: dict[str, Any]
            if isinstance(session.error, dict):
                error = session.error
            else:
                error = {"message": str(session.error)} if nonempty_error(session.error) else {}
            error[turn_state.HELD_RESULT_FINALIZED_KEY] = True
            session.error = error
    if touch:
        session.touch()


def is_overload_failure(session: SessionState) -> bool:
    return (
        session.status == "failed"
        and isinstance(session.error, dict)
        and session.error.get("codexErrorInfo") == OVERLOAD_ERROR_INFO
    )


def clear_overload_resume(session: SessionState) -> None:
    session.reset_overload_retry()
    if isinstance(session.hold, turn_state.OverloadWait):
        session.clear_hold()


def begin_overload_resume_wait(session: SessionState, result: dict[str, Any]) -> bool:
    count = session.overload_resume_count
    if count >= len(OVERLOAD_RESUME_DELAYS_SECONDS):
        clear_overload_resume(session)
        return False
    session.hold_result(
        turn_state.OverloadWait(result, asyncio.get_running_loop().time() + OVERLOAD_RESUME_DELAYS_SECONDS[count])
    )
    session.advance_overload_retry()
    session.api_error = {
        "type": OVERLOAD_ERROR_INFO,
        "http_status": None,
        "first_at": session.overload_first_at,
        "count": session.overload_resume_count,
    }
    state_publication.notify_touch_listeners(session)
    return True


def clear_usage_limit_wait(session: SessionState) -> None:
    session.reset_usage_limit_retry()
    if isinstance(session.hold, turn_state.UsageLimitWait):
        session.clear_hold()


class ConnectionFailureFields(TypedDict):
    connectionFailures: dict[str, str]
    connectionDetails: dict[str, dict[str, Any]]


def _connection_failure_fields(session: SessionState) -> ConnectionFailureFields:
    return {
        "connectionFailures": dict(session.claude_connection_failures),
        quota_failure.CONNECTION_DETAILS_KEY: {
            kind: {
                **detail,
                "waits": detail["waits"] and usage_limit_policy.should_wait("claude", detail.get("limitType")),
            }
            for kind, detail in session.claude_connection_failure_details.items()
        },
    }


@dataclasses.dataclass(frozen=True)
class FailedConnections:
    failures: dict[str, str]
    details: dict[str, dict[str, Any]]
    subscription_retry_at: float | None

    @classmethod
    def of(cls, session: SessionState) -> FailedConnections:
        return cls(
            dict(session.claude_connection_failures),
            dict(session.claude_connection_failure_details),
            session.claude_subscription_retry_at,
        )

    def apply_to(self, session: SessionState) -> None:
        session.claude_connection_failures = dict(self.failures)
        session.claude_connection_failure_details = dict(self.details)
        session.claude_subscription_retry_at = self.subscription_retry_at


FAILED_CONNECTIONS: contextvars.ContextVar[FailedConnections | None] = contextvars.ContextVar(
    "FAILED_CONNECTIONS", default=None
)


def _default_role(session: SessionState) -> Literal["orchestrator", "delegate"]:
    return "orchestrator" if session.model_type == "cli" else "delegate"


def connection_choices(
    role: str, *, env: Mapping[str, str], payg_mode: config_resolution.PaygMode = "all"
) -> claude_connection.Candidates:
    """週予算を確かめられない間は従量課金だけを外し、ほかの接続で仕事を続ける。 pyfltr: allow-comment(判断の理由)"""
    try:
        return claude_connection.candidates(role, env=env, payg_mode=payg_mode)
    except (OSError, ValueError, sqlite3.Error) as error:
        if payg_mode == "only":
            raise
        _LOG.warning("利用枠の観測を読めないため、従量課金を除いて次の接続を選びます: %s", error)
        return claude_connection.candidates(role, env=env, payg_mode="exclude")


def _subscription_blocked(session: SessionState) -> bool:
    from agent_toolkit._agents_server import launch_admission  # noqa: PLC0415

    try:
        block = launch_admission.claude_subscription_block(
            session.model_type or "delegate", new_work=configured_model.session_new_work(session)
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        _LOG.warning("週次枠の観測を読めないため、サブスクリプションで続けます: %s", error)
        return False
    return block is not None


def begin_usage_limit_wait(session: SessionState, result: dict[str, Any]) -> bool:
    if session.interrupt_requested:
        return False
    limit = session.usage_limit
    failure_text = str(result.get("error", "")) + str(result.get("agent_message", ""))
    credit_shortage = api_credits.is_credit_shortage(failure_text)
    current = session.claude_connection or ("api" if session.claude_api_env_file else "inherit")

    credit_error = (current in claude_connection.API_KINDS or current == "api") and (
        credit_shortage or "usage limit" in failure_text.casefold()
    )
    failure = result.get("error")
    auth_error = (
        not session.availability_checked or current in claude_connection.API_KINDS or current == "api"
    ) and quota_failure.authentication(failure)
    if result.get("status") != "failed" or not (auth_error or credit_error or limit is not None and limit.is_wait_target):
        clear_usage_limit_wait(session)
        return False
    original_error = result.get("error")
    role = session.claude_role or _default_role(session)
    reason: quota_failure.ConnectionReason = (
        "authentication" if auth_error else "api_credits" if credit_error else "usage_limit"
    )
    if current == "credits" and credit_shortage:
        api_credits.record_shortage("claude", source=session.claude_credit_source)
    _LOG.info(
        "claude_connection_failed session_id=%s connection=%s phase=turn reason=%s",
        session.session_id,
        current,
        reason,
    )
    if current == "inherit" and auth_error:
        return False
    if connection_limit.current() is not None:
        choices = claude_connection.Candidates(())
    elif current == "inherit":
        choices = claude_connection.Candidates((claude_connection.Connection("inherit"),))
    else:
        choices = connection_choices(role, env=child_environment.inherited())
    session.claude_connection_failures[current] = str(original_error or result.get("agent_message") or "利用不能")
    order = [connection.kind for connection in choices.connections]
    connections = choices.connections
    if role == "delegate":
        connections = api_credits.order(connections, lambda connection: connection.kind, engine="claude")
    following = tuple(
        choice
        for choice in connections
        if choice.kind != current
        and choice.kind != "inherit"
        and choice.kind not in session.claude_connection_failures
        and current != "inherit"
    )
    wait_for_subscription = reason == "usage_limit" and current in {"subscription", "inherit"}
    session.claude_connection_failure_details[current] = dict(_connection_detail(reason, limit, original_error))
    payg_reason = next((message for message in choices.diagnostics if message.startswith("payg:")), None)
    if (
        role == "delegate"
        and current == "credits"
        and following
        and following[0].kind == "subscription"
        and _subscription_blocked(session)
    ):
        following = following[1:]
        if following and following[0].kind == "payg" and configured_model.has_other_pass1_candidate(session):
            payg_reason = "同じ工程に従量課金なしで起動できる別候補がある"
            following = ()
    routes = usage_limit_policy.routes("claude", limit.limit_type) if reason == "usage_limit" and limit is not None else ()
    if routes[:1] == ("candidate",) and (handoff := _candidate_handoff(session, limit, original_error)) is not None:
        clear_usage_limit_wait(session)
        result["error"] = handoff
        return False
    if wait_for_subscription and routes and "connection" not in routes:
        payg_reason = "期間配分の方針が、別の接続へ移らずに解除を待つ"
        following = ()
    if following and (role == "delegate" or wait_for_subscription):
        selected = following[0]
        if (
            current == "subscription"
            and selected.kind in claude_connection.API_KINDS
            and limit is not None
            and limit.is_wait_target
        ):
            now = time.time()
            session.claude_subscription_retry_at = now + limit.delay_seconds(now)
        session.claude_api_env_file = selected.api_env_file
        session.claude_connection = selected.kind
        session.claude_role = role
        session.hold_result(turn_state.ClaudeConnectionWait(result))
        if limit is not None and limit.is_wait_target:
            _record_usage_limit_error(session, limit, original_error)
        _LOG.info(
            "claude_api_switch session_id=%s previous=%s selected=%s reason=%s limit_type=%s",
            session.session_id,
            current,
            selected.kind,
            reason,
            limit.limit_type if limit else "credits",
        )
        state_publication.notify_touch_listeners(session)
        return True
    if "payg" in session.claude_connection_failures:
        payg_reason = "従量課金の接続も失敗した"
    payg_reason = payg_reason or "許可済みの従量課金接続が候補にない"
    prior = session.claude_connection_failure_details.get("subscription", {})
    if current in claude_connection.API_KINDS and prior.get("waits") and "subscription" in order:
        retry_at = session.claude_subscription_retry_at
        limit = claude_usage_limit.UsageLimitState("rejected", prior["limitType"], int(retry_at) if retry_at else None)
        _return_to_subscription_wait(session, limit)
    elif (
        auth_error
        or not choices.connections
        or credit_error
        and role == "orchestrator"
        or not wait_for_subscription
        and role == "delegate"
        and len(order) > 1
    ):
        result["error"] = {
            "message": "Claude接続候補が全て不成立。APIの残高とサブスクリプションの利用枠を確認する。"
            + "; ".join(dict.fromkeys((*choices.diagnostics, payg_reason))),
            "cause": original_error,
            **_connection_failure_fields(session),
        }
        return False
    if credit_error and limit is None:
        limit = claude_usage_limit.UsageLimitState("rejected", "api_credits", None)
        if "subscription" not in order:
            payg_reason = "サブスクリプションの課金先を確認できない。確認できれば残高を待たずに続ける"
    assert limit is not None
    if (handoff := _candidate_handoff(session, limit, original_error)) is not None:
        clear_usage_limit_wait(session)
        result["error"] = handoff
        return False
    hold = _usage_limit_hold(result, limit)
    session.hold_result(hold)
    session.advance_usage_limit_retry()
    _record_usage_limit_error(session, limit, hold.result["error"], payg_reason=payg_reason)
    schedule_payg_check(session)
    return True


def _candidate_handoff(
    session: SessionState, limit: claude_usage_limit.UsageLimitState | None, cause: Any
) -> configured_model.ChangedModelError | None:
    if (
        limit is None
        or "candidate" not in usage_limit_policy.routes("claude", limit.limit_type)
        or connection_limit.current() is not None
        or not configured_model.has_other_pass1_candidate(session)
    ):
        return None
    _LOG.info("claude_limit_handoff session_id=%s limit_type=%s", session.session_id, limit.limit_type)
    message = cause.get("message") if isinstance(cause, dict) else cause
    error: configured_model.ChangedModelError = {
        "message": "利用上限で拒否され、期間配分の方針が解除を待たないため、別の候補の後任へ引き継ぐ"
        + (f"（{message}）" if message else ""),
        "apiErrorStatus": 429,
        "configuredModelChanged": True,
        "usageLimit": {"type": limit.limit_type, "resetsAt": limit.resets_at_iso()},
    }
    return cast(configured_model.ChangedModelError, {**error, **_connection_failure_fields(session)})


def _return_to_subscription_wait(session: SessionState, limit: claude_usage_limit.UsageLimitState) -> None:
    session.usage_limit = limit
    session.claude_connection = "subscription"
    session.claude_api_env_file = None
    session.claude_subscription_retry_at = None


def _usage_limit_hold(result: dict[str, Any], limit: claude_usage_limit.UsageLimitState) -> turn_state.UsageLimitWait:
    original = result.get("error")
    error: dict[str, Any] = (
        dict(original) if isinstance(original, dict) else {"message": str(original or "Claude usage limit reached")}
    )
    error["usageLimit"] = {"type": limit.limit_type, "resetsAt": limit.resets_at_iso()}
    resume_at = asyncio.get_running_loop().time() + limit.delay_seconds(time.time())
    return turn_state.UsageLimitWait({**result, "error": error}, resume_at)


def schedule_payg_check(session: SessionState) -> None:
    error = session.api_error or {}
    error.pop("payg_check_at", None)
    session.claude_payg_check_at = None
    if _waits_for_credits(session):
        session.claude_payg_check_at = asyncio.get_running_loop().time() + PAYG_CHECK_SECONDS
    elif _waits_for_subscription(session):
        delay = PAYG_FAILED_CHECK_SECONDS if "payg" in session.claude_connection_failures else PAYG_CHECK_SECONDS
        session.claude_payg_check_at = asyncio.get_running_loop().time() + delay
        if session.claude_connection == "subscription":
            error["payg_check_at"] = (
                datetime.datetime.fromtimestamp(time.time() + delay).astimezone().isoformat(timespec="seconds")
            )
    state_publication.notify_touch_listeners(session)


def _waits_for_subscription(session: SessionState) -> bool:
    kind = session.claude_connection or "inherit"
    return (
        session.engine == "claude"
        and not session.interrupt_requested
        and isinstance(session.hold, turn_state.UsageLimitWait)
        and kind in {"subscription", "inherit"}
        and session.claude_connection_failure_details.get(kind, {}).get("waits") is True
    )


def _waits_for_credits(session: SessionState) -> bool:
    return (
        session.engine == "claude"
        and session.claude_connection == "credits"
        and not session.interrupt_requested
        and isinstance(session.hold, turn_state.UsageLimitWait)
    )


def waited_limit_type(session: SessionState) -> str | None:
    """`session.usage_limit`は、待ち始めた後に別の枠の通知で変わりうるため使わない。
    pyfltr: allow-comment(判断の理由)
    """
    if not _waits_for_subscription(session):
        return None
    return session.claude_connection_failure_details[session.claude_connection or "inherit"].get("limitType")


def payg_check_due(session: SessionState) -> bool:
    if not _waits_for_subscription(session) and not _waits_for_credits(session):
        return False
    due = session.claude_payg_check_at
    return due is None or asyncio.get_running_loop().time() >= due


def next_route(session: SessionState) -> claude_connection.Connection | configured_model.ChangedModelError | None:
    if _waits_for_credits(session):
        return _usable_after_credits(session)
    limit = session.usage_limit
    if limit is None:
        return None
    for route in usage_limit_policy.routes("claude", limit.limit_type):
        if route == "connection" and (selected := usable_payg(session)) is not None:
            return selected
        cause = session.pending_result["error"] if session.pending_result is not None else None
        if route == "candidate" and (handoff := _candidate_handoff(session, limit, cause)) is not None:
            return handoff
    return None


def _usable_after_credits(session: SessionState) -> claude_connection.Connection | None:
    if connection_limit.current() is not None:
        return None
    role = session.claude_role or _default_role(session)
    choices = claude_connection.candidates(role, env=child_environment.inherited(), payg_mode="all")
    return next((choice for choice in choices.connections if choice.kind not in session.claude_connection_failures), None)


def usable_payg(session: SessionState) -> claude_connection.Connection | None:
    if connection_limit.current() is not None or session.claude_connection != "subscription":
        return None
    role = session.claude_role or _default_role(session)
    limit = session.usage_limit
    waits = limit is None or usage_limit_policy.should_wait("claude", limit.limit_type)
    if role == "delegate" and waits and configured_model.has_other_pass1_candidate(session):
        return None
    choices = claude_connection.candidates(role, env=child_environment.inherited(), payg_mode="all")
    selected = next((choice for choice in choices.connections if choice.kind == "payg"), None)
    if selected is None or not config_resolution.payg_turn_fits(
        "claude", model=session.model, role=engine_types.claude_connection_role(session.model_type)
    ):
        return None
    return selected


def begin_payg_retry(session: SessionState, selected: claude_connection.Connection) -> None:
    assert isinstance(session.hold, turn_state.UsageLimitWait)
    result = session.hold.result
    if session.claude_connection == "credits":
        session.usage_limit = None
        _switch_connection(session, selected, result)
        return
    limit = session.usage_limit
    now = time.time()
    session.claude_subscription_retry_at = (
        now + limit.delay_seconds(now)
        if limit is not None and limit.is_wait_target
        else now + max(0.0, session.hold.resume_at - asyncio.get_running_loop().time())
    )
    session.claude_connection_failures.pop("payg", None)
    session.claude_connection_failure_details.pop("payg", None)
    _switch_connection(session, selected, result)
    _LOG.info("claude_payg_retry session_id=%s turn=%s", session.session_id, session.turn_seq)
    state_publication.notify_touch_listeners(session)


def _switch_connection(session: SessionState, selected: claude_connection.Connection, result: Any) -> None:
    session.claude_connection = selected.kind
    session.claude_api_env_file = selected.api_env_file
    session.claude_payg_check_at = None
    session.hold_result(turn_state.ClaudeConnectionWait(result))


def hold_after_payg_refusal(session: SessionState, turn: HeldTurn, refusal: payg_spending.Refused) -> bool:
    prior = session.claude_connection_failure_details.get("subscription", {})
    if session.interrupt_requested or session.claude_connection != "payg" or prior.get("waits") is not True:
        return False
    retry_at = session.claude_subscription_retry_at
    limit = claude_usage_limit.UsageLimitState("rejected", prior.get("limitType"), int(retry_at) if retry_at else None)
    _return_to_subscription_wait(session, limit)
    held = dataclasses.replace(turn, hold=_usage_limit_hold(turn.hold.result, limit))
    held.restore(session)
    session.advance_usage_limit_retry()
    _record_usage_limit_error(session, limit, held.hold.result["error"], payg_reason=str(refusal))
    schedule_payg_check(session)
    return True


class ConnectionDetail(TypedDict):
    reason: quota_failure.ConnectionReason
    waits: bool
    apiErrorStatus: NotRequired[int]
    limitType: NotRequired[str | None]
    resetsAt: NotRequired[str | None]


def _connection_detail(
    reason: quota_failure.ConnectionReason, limit: claude_usage_limit.UsageLimitState | None, error: Any
) -> ConnectionDetail:
    detail: ConnectionDetail = {"reason": reason, "waits": False}
    status = error.get("apiErrorStatus") if isinstance(error, dict) else None
    if isinstance(status, int) and not isinstance(status, bool):
        detail["apiErrorStatus"] = status
    if reason == "usage_limit" and limit is not None:
        detail["limitType"] = limit.limit_type
        detail["resetsAt"] = limit.resets_at_iso()
        detail["waits"] = limit.is_wait_target
    return detail


def usage_recovered(limit_type: str | None, since: float) -> bool:
    """窓はSDKの利用枠通知（`seven_day`など）と`/usage`の読取（`weekly_all`、モデル別の`weekly_scoped`など）で名前と範囲
    の書き方が異なるため、表示と同じ正規化で照合し、別モデルの窓と混同しない。
    待ちに入った後の観測だけを根拠にする。
    動いているturnを無用に止めないためである。
    使用率も拒否も示さない観測は読まない。
    5時間枠の通知は使用率を持たないことが多く、数えると、直前の`/usage`が示した回復を隠す。
    pyfltr: allow-comment(外部制約)
    """
    if limit_type is None:
        session = _latest_window("five_hour")
        ended = session is None or not _exhausted(session) or 0 < (session.get("resets_at") or 0.0) <= time.time()
        return ended and usage_recovered("seven_day", since)
    latest = _latest_window(limit_type)
    return latest is not None and (latest.get("observed_at") or 0.0) > since and not _exhausted(latest)


def usage_observed_at(limit_type: str | None) -> float | None:
    if limit_type is None:
        weekly = usage_observed_at("seven_day")
        session = usage_observed_at("five_hour")
        return weekly if weekly is None or session is None else min(weekly, session)
    latest = _latest_window(limit_type)
    return None if latest is None else latest.get("observed_at")


def _exhausted(window: usage_observation.StoredWindow) -> bool:
    used = window.get("used_percent")
    return bool(window.get("rejected")) or not isinstance(used, (int, float)) or used >= RECOVERED_BELOW_PERCENT


def _latest_window(limit_type: str) -> usage_observation.StoredWindow | None:
    if limit_type not in claude_usage_limit.REPORT_WINDOWS:
        return None
    target = claude_usage_limit.REPORT_WINDOWS[limit_type]
    account = usage_settings.read_metadata("claude").get("account", "local-claude")
    windows = [
        window
        for window in usage_observation.latest_windows("claude", account)
        if (window.get("rejected") or window.get("used_percent") is not None)
        and (normalized := config_usage.normalized_window(window))["window_id"] == target[0]
        and normalized["scope"] == target[1]
    ]
    return max(windows, key=lambda window: window.get("observed_at") or 0.0, default=None)


def resume_on_usage_recovery(session: SessionState, limit: claude_usage_limit.UsageLimitState) -> bool:
    """Claude Code本体は429の応答が示す解除予定時刻まで、APIを呼ばずにturnの中で待つ。
    pyfltr: allow-comment(外部制約)
    """
    if session.interrupt_requested or session.claude_api_resume_pending:
        return False
    now = asyncio.get_running_loop().time()
    if isinstance(session.hold, turn_state.UsageLimitWait):
        if session.hold.resume_at <= now:
            return False
        result = session.hold.result
    elif session.hold is None:
        result = {
            "status": "failed",
            "agent_message": session.agent_message,
            "error": {
                "message": limit.describe(),
                "apiErrorStatus": 429,
                "usageLimit": {"type": limit.limit_type, "resetsAt": limit.resets_at_iso()},
            },
        }
    else:
        return False
    session.hold_result(turn_state.UsageLimitWait(result, now))
    _LOG.info(
        "claude_usage_recovered session_id=%s turn=%s limit_type=%s",
        session.session_id,
        session.turn_seq,
        limit.limit_type,
    )
    state_publication.notify_touch_listeners(session)
    return True


def retry_followups(session: SessionState) -> tuple[str, ...]:
    if session.usage_retry_since is None:
        return ()
    return session.followup_prompts[session.usage_retry_followups :]


def _record_usage_limit_error(
    session: SessionState, limit: claude_usage_limit.UsageLimitState, error: Any, *, payg_reason: str | None = None
) -> None:
    http_status = error.get("apiErrorStatus") if isinstance(error, dict) else None
    previous = session.api_error or {}
    session.api_error = {
        **previous,
        "type": USAGE_LIMIT_ERROR_TYPE,
        "connection_failures": {
            kind: {key: detail[key] for key in ("reason", "limitType") if key in detail}
            for kind, detail in session.claude_connection_failure_details.items()
        },
        "payg_reason": payg_reason,
        "http_status": http_status if isinstance(http_status, int) else None,
        "first_at": previous.get("first_at") or session.usage_limit_first_at or local_now(),
        "count": max(1, session.usage_limit_wait_count, previous.get("count", 0)),
        "limit_type": limit.limit_type,
        "resets_at": limit.resets_at_iso() or previous.get("retry_at"),
    }


def begin_auto_resume_wait(session: SessionState, result: dict[str, Any]) -> float | None:
    deadline = asyncio.get_running_loop().time() + AUTO_RESUME_DEADLINE_SECONDS
    session.hold_result(turn_state.BackgroundWait(result, deadline))
    return auto_resume_wait_deadline(session)


def release_auto_resume_hold(session: SessionState) -> bool:
    """次のturnの開始を観測した時点で、前のturnの自動再開待ちの保留を解除し、解除したかを返す。
    保留した結果は前のturnの待機表明であり、その待機期限は完了通知を待つ間だけに作用させる。
    通知で次のturnが始まった後も残すと、backendの待機ループとMCP層の常駐監視が期限の到来で実行中のturnより先に古い待
    機表明を公開する。 pyfltr: allow-comment(判断の理由)
    """
    if not is_background_completion_wait(session):
        return False
    session.clear_hold()
    return True


def record_unobserved_sessions(session: SessionState, session_ids: set[str], *, touch: bool = True) -> None:
    _merge_error_identifiers(session, UNOBSERVED_SESSIONS_KEY, session_ids)
    if touch:
        session.touch()


def _merge_error_identifiers(session: SessionState, key: str, identifiers: set[str]) -> None:
    if not identifiers:
        return
    merged = set(identifiers)
    current = session.error
    error: dict[str, Any]
    if isinstance(current, dict):
        error = dict(current)
    elif nonempty_error(current):
        error = {"message": str(current)}
    else:
        error = {}
    existing_identifiers = error.get(key)
    if isinstance(existing_identifiers, list):
        merged.update(item for item in existing_identifiers if isinstance(item, str))
    error[key] = sorted(merged)
    session.error = error


_LOG = logging.getLogger("agent-toolkit.agents-server.state")
