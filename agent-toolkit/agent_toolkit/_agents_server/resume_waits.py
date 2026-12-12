"""孫sessionの終了、Codexの過負荷、Claudeの利用上限の解除を待って同じsessionを継続する自動再開の状態遷移。"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Iterable
from typing import Any

from agent_toolkit._agents_server import (
    api_credits,
    child_environment,
    configured_model,
    result_contract,
    state_publication,
    turn_state,
)
from agent_toolkit._agents_server.result_projection import nonempty_error
from agent_toolkit._agents_server.state import SessionState, utc_now
from agent_toolkit._atk import claude_connection, config_usage, usage_limit_policy
from agent_toolkit._common import claude_usage_limit, connection_limit, quota_failure, usage_observation, usage_settings

# Claude CodeのBashツールが背景実行へ許す実行時間の上限（ミリ秒を秒へ換算）。Claude Code 2.1.291の
# Bashツールの入力スキーマは背景実行の`timeout`を「default 1800000, max 7200000」と説明し、上限に達した
# バックグラウンドタスクを止めて完了通知を送る。本体の実装は環境変数による上限の引き上げも受け付けるため、
# この値は環境変数を設定しない場合の上限である。
CLAUDE_BACKGROUND_BASH_MAX_SECONDS = 7200.0


# 終了上限を持つBash背景実行の完了通知が届かない場合に打ち切る期限。対象の寿命は`auto_resume_wait_deadline`で判定する。
# 保留が待つBashバックグラウンドタスクの完了通知は背景実行の上限以内に
# 届くため、上限より短い期限は稼働中のバックグラウンドタスクを待つ保留を打ち切ってしまう。完了通知の配送と再開turnの開始に
# 要する時間の余裕を上限へ加える。結果保持期限とは目的が異なり、値も共有しない。
AUTO_RESUME_DEADLINE_SECONDS = CLAUDE_BACKGROUND_BASH_MAX_SECONDS + 600.0


UNFINISHED_BACKGROUND_TASKS_KEY = "unfinishedBackgroundTasks"
"""保留した結果を確定した時点で稼働中だったバックグラウンドタスクの識別子を`error`へ記録する項目名。"""


UNOBSERVED_SESSIONS_KEY = "unobservedSessions"
"""終了を観測していなかった孫sessionの識別子を`error`へ記録する項目名。

保留の確定に加え、自動再開を消費した後のturnの終了など保留と無関係な処理でも記録する。
"""


# 起動の可用性確認を過ぎた後にCodexのturnがモデルの過負荷で終了した場合に、同じsessionへ継続を送るまでの待機秒数。
# 直後の再送では過負荷が解けなかった観測があるため待機を置き、間隔を広げる。上限に達しても解けない場合は
# 最後の失敗を公開し、その候補を次回の起動の除外対象として記録して、委譲元の起動し直しで別のモデルへ移す。
OVERLOAD_RESUME_DELAYS_SECONDS = (15.0, 30.0, 60.0)


OVERLOAD_ERROR_INFO = "serverOverloaded"


# Claude CodeのWeekly limitと5時間の利用上限の解除待ちを`api_error`の`type`で示す値。
# 解除まで待ち、別の候補には切り替えない。pyfltr: allow-comment
USAGE_LIMIT_ERROR_TYPE = turn_state.USAGE_LIMIT_ERROR_TYPE
OUTSIDE_WAIT_SETTING_KEY = "usageLimitOutsideWaitSetting"
"""設定`claude_usage_limit_wait`が待たない利用上限で、保留せずに失敗とした`error`の印。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class HeldTurn:
    """追送が拒否された場合に戻す保留結果。待機対象は現在の集合を維持し、観測済みの完了を取り消さない。"""

    hold: turn_state.ResultHold
    turn_seq: int
    turn_id: str
    started_at: str
    codex_self_message_observed: bool

    @classmethod
    def capture(cls, session: SessionState) -> HeldTurn | None:
        if not is_observation_preserving_reply(session):
            return None
        assert session.hold is not None
        return cls(
            session.hold,
            session.turn_seq,
            session.turn_id,
            session.started_at,
            session.codex_self_message_observed,
        )

    def restore(self, session: SessionState) -> None:
        """未受理の追送を取り消し、同じ待機対象の観測を継続できる保留へ戻す。"""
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
    """Claude Code CLIが次のturnを開始し得る状態と報告しているかを返す。

    CLIは`session_state_changed`の`idle`を、保留した結果の送出と背景エージェントの待機を終えて
    次のturnが発生しないと確定した時点で発行する（Claude Code 2.1.289のスキーマ記述
    「authoritative turn-over signal」）。turnの終了前にキューへ入った完了通知は、`ResultMessage`の
    後に`idle`を送らず次のturnを開始させるため、`ResultMessage`の受信時点の最新の報告は`running`のままとなる。
    報告を一度も受けていないsessionでは判定に使わない。
    """
    return session.cli_turn_state is not None and session.cli_turn_state != "idle"


def has_pending_auto_resume_targets(session: SessionState) -> bool:
    """自動再開が追跡する子session、Codexの子thread、Claude taskまたはCLIの次のturnが残るかを返す。

    Claude・Codex backendとMCP層は、開始、解除、再開の全条件で本述語だけを使う。
    追跡集合（`live_tasks`・`live_child_session_ids`）だけでは、Stop hookの実行中などturnの最終応答から
    `ResultMessage`までの間にバックグラウンドタスクが終わった場合を判別できない。その完了通知で集合は空になるが、
    CLIは`ResultMessage`の後に完了通知の再開turnを開始する。このためCLIのturn状態の報告も判定へ加える。
    一方、シェルのバックグラウンドタスクが動いている間もCLIは`idle`を報告するため、追跡集合も残す。
    観測したホストのバージョンと順序は`docs/development/audit-records.md`
    「agent-toolkit/agent_toolkit/_agents_server/claude.py：結果の保留とturn状態の報告：2026年10月4日」にある。
    """
    return bool(
        session.live_tasks or session.live_child_session_ids or session.codex_live_subagent_thread_ids
    ) or cli_turn_may_continue(session)


def is_background_completion_wait(session: SessionState) -> bool:
    """期限の有無から独立して、子と背景処理の完了待ちの保留を識別する。"""
    return isinstance(session.hold, turn_state.BackgroundWait)


def is_observation_preserving_reply(session: SessionState) -> bool:
    return isinstance(session.hold, turn_state.BackgroundWait | turn_state.ResultContractWait)


def auto_resume_wait_deadline(session: SessionState) -> float | None:
    """待機対象自身の終了上限を根拠に適用できる通知期限だけを返す。

    子session・Codexの子thread・Claude背景エージェントの寿命にはBashの上限を適用できない。
    種類が未判明のtaskと、taskなしでCLIが継続を報告する間も、終了の観測まで追跡する。
    上限のない対象を観測した保留は、その対象の終了後に届く再開turnまで期限なしを維持する。
    対象の終了通知から次のturnの開始通知までの間にも、古いBash期限を復活させない。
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
    """明示の待機表明ではなく、未回収のagents_server子だけが残る最終結果か返す。"""
    result = session.pending_result
    return bool(
        result is not None
        and is_background_completion_wait(session)
        and result["status"] == "completed"
        and isinstance(message := result.get("agent_message"), str)
        and message.strip()
        and not result_contract.is_session_wait_statement(session, message)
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
    """保留したturn結果を公開可能な終了状態へ移す。

    過負荷の自動継続と利用上限の解除待ちの継続を送る処理だけが`keep_resume_chain`を真にし、連鎖の回数と開始時刻を引き継ぐ。
    それ以外（`kill`、期限を持たない利用上限・過負荷の保留への委譲元の`send_message`、期限到来、ストリーム終端）は連鎖を終える。
    子session・バックグラウンドタスクの完了待ちの保留への`send_message`は本関数で確定せず、待機対象を引き継いで新しいturnを開始する。
    連鎖を終える確定では、確定の時点で稼働中のバックグラウンドタスクと終了を観測していない孫sessionを`error`へ記録し、
    待機対象が残るか再開turnの結果を受け取れずに確定したことを`heldResultFinalized`で示す。
    保留した結果は待機表明であり、待機対象が残るまま公開する結果は再開turnの結果ではないことを委譲元へ示すためである。
    追跡集合から既に外した未観測の孫sessionは`unobserved_sessions`で渡す。既存の`error`の内容は保つ。
    未回収の子だけが残る最終応答は、既に終了を観測した子の識別子も記録し、待機表明の印を付けない。
    """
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
    """turnがCodexのモデルの過負荷で失敗したかを返す。"""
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
    """過負荷で終了したturnの結果を保留し、待機後の継続を予定する。

    上限に達していれば保留せずに連鎖を終えて偽を返し、呼び出し元は結果をそのまま公開する。
    待機中は既存の`api_error`へ種別`serverOverloaded`とHTTP状態が不明であることを記録して状態の読者へ公開する。
    """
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


def _connection_failure_fields(session: SessionState, *, only_multiple: bool = False) -> dict[str, Any]:
    if only_multiple and len(session.claude_connection_failures) <= 1:
        return {}
    return {
        "connectionFailures": dict(session.claude_connection_failures),
        quota_failure.CONNECTION_DETAILS_KEY: dict(session.claude_connection_failure_details),
    }


def begin_usage_limit_wait(session: SessionState, result: dict[str, Any], *, report_outside: bool = False) -> bool:
    """利用枠・API残高・認証の失敗を、次の接続または解除待ちへ進める。

    最後に報告された利用枠が待機の対象でなければ保留せずに連鎖を終えて偽を返し、呼び出し元は従来どおり扱う。
    通常の委譲先は役割別の後続接続を選び、その接続とAPI環境ファイルの所在だけを保持して再開を予定する。
    解除待ちでは結果の`error.usageLimit`と`api_error`へ種類と解除予定時刻を記録し、状態の読者へ公開する。
    待機は`auto_resume_deadline`と`retention_deadline`の対象にせず、回数でも打ち切らない。
    """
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
    # 認証・権限の不受理は同じ接続での再試行では解消しない。起動前の認証失敗に加え、API接続では
    # 一度成功した後のturnの不受理も次の候補へ移す根拠にする（使用順の次の候補での継続）。
    auth_error = (
        (not session.availability_checked or current in claude_connection.API_KINDS or current == "api")
        and isinstance(failure, dict)
        and (
            failure.get("apiErrorStatus") in {401, 403}
            or any(marker in str(failure).casefold() for marker in ("authentication_error", "invalid_api_key", "not logged in"))
        )
    )
    if result.get("status") != "failed" or not (auth_error or credit_error or limit is not None and limit.is_wait_target):
        clear_usage_limit_wait(session)
        return False
    original_error = result.get("error")
    role = session.claude_role or ("orchestrator" if session.model_type == "cli" else "delegate")
    reason = "authentication" if auth_error else "api_credits" if credit_error else "usage_limit"
    if current == "credits" and credit_shortage:
        # 同じプロセスで後から起動する委譲先がクレジットで同じ失敗を繰り返さないよう、観測を一定時間共有する。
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
        choices = claude_connection.candidates(role, env=child_environment.inherited(), payg_mode="all")
    session.claude_connection_failures[current] = str(original_error or result.get("agent_message") or "利用不能")
    order = [connection.kind for connection in choices.connections]
    connections = choices.connections
    if role == "delegate":
        # 新規の会話の開始順と同じ実効順序で後続を選び、残高不足で後ろへ回した`credits`を先に再試行しない。
        connections = api_credits.order(connections, lambda connection: connection.kind, engine="claude")
    # 後続は、実効順序のうち現在以外でこのsessionがまだ失敗していない接続とする。
    # 起動時の接続順は残高不足の共有などで設定上の順序と異なりうるため、設定上の順序で現在より前の候補も含める。
    following = tuple(
        choice
        for choice in connections
        if choice.kind != current
        and choice.kind != "inherit"
        and choice.kind not in session.claude_connection_failures
        and current != "inherit"
    )
    scoped_limit = limit if current in {"subscription", "inherit"} and limit and limit.is_wait_target else None
    waits_for_limit = scoped_limit is not None and usage_limit_policy.should_wait("claude", scoped_limit.limit_type)
    wait_for_subscription = current == "subscription" and waits_for_limit
    session.claude_connection_failure_details[current] = _connection_detail(reason, limit, original_error)
    if wait_for_subscription:
        following = ()
    elif (
        role == "delegate"
        and current == "credits"
        and following
        and following[0].kind == "subscription"
        and configured_model.claude_quota_block() is not None
    ):
        following = following[1:]
        if following and following[0].kind == "payg" and configured_model.has_other_pass1_candidate(session):
            following = ()
    if (
        role == "delegate"
        and following
        and current == "subscription"
        and following[0].kind == "payg"
        and limit is not None
        and limit.is_wait_target
        and not wait_for_subscription
        and configured_model.has_other_pass1_candidate(session)
    ):
        resets_at = limit.resets_at_iso()
        result["error"] = {
            "message": (
                "Claudeのサブスクリプションが利用上限に達した。"
                "同じ工程にサブスクリプション等で起動できる他候補があるため従量課金へ移らず終了する。"
                "handoff_fromで後任へ引き継ぐ。"
            ),
            "apiErrorStatus": 429,
            "usageLimit": {"type": limit.limit_type, "resetsAt": resets_at},
            "cause": original_error,
            **_connection_failure_fields(session, only_multiple=True),
        }
        if reason == "usage_limit" and report_outside:
            result["error"][OUTSIDE_WAIT_SETTING_KEY] = True
        return False
    if role == "delegate" and following:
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
    if reason == "usage_limit" and scoped_limit is not None and not waits_for_limit:
        outside_error = {
            "message": (
                f"Claudeの利用上限（{scoped_limit.limit_type}）は設定`claude_usage_limit_wait`の待つ範囲の外のため、"
                "解除を待たずに終了する。"
            ),
            "apiErrorStatus": 429,
            "usageLimit": {"type": scoped_limit.limit_type, "resetsAt": scoped_limit.resets_at_iso()},
            "cause": original_error,
            **_connection_failure_fields(session, only_multiple=True),
        }
        if report_outside:
            outside_error[OUTSIDE_WAIT_SETTING_KEY] = True
        result["error"] = outside_error
        return False
    if (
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
            + "; ".join(choices.diagnostics),
            "cause": original_error,
            **_connection_failure_fields(session),
        }
        return False
    if credit_error and limit is None:
        limit = claude_usage_limit.UsageLimitState("rejected", "api_credits", None)
    assert limit is not None
    error: dict[str, Any] = (
        dict(original_error)
        if isinstance(original_error, dict)
        else {"message": str(original_error or "Claude usage limit reached")}
    )
    resets_at = limit.resets_at_iso()
    error["usageLimit"] = {"type": limit.limit_type, "resetsAt": resets_at}
    result = {**result, "error": error}
    session.hold_result(turn_state.UsageLimitWait(result, asyncio.get_running_loop().time() + limit.delay_seconds(time.time())))
    session.advance_usage_limit_retry()
    _record_usage_limit_error(session, limit, error)
    state_publication.notify_touch_listeners(session)
    return True


def _connection_detail(reason: str, limit: claude_usage_limit.UsageLimitState | None, error: Any) -> dict[str, Any]:
    """接続ごとの拒否の判定を、失敗の時点で確定する。本文は含めない。

    解除まで待つかは、失敗した接続のアカウントの設定で決まるため、そのアカウントで失敗を観測したこの時点で判断し、
    読者（process-loopのスーパーバイザー）が後から別のアカウントの設定で判定し直さないようにする。
    pyfltr: allow-comment
    """
    detail: dict[str, Any] = {"reason": reason, "waits": False}
    status = error.get("apiErrorStatus") if isinstance(error, dict) else None
    if isinstance(status, int) and not isinstance(status, bool):
        detail["apiErrorStatus"] = status
    if reason == "usage_limit" and limit is not None:
        detail["limitType"] = limit.limit_type
        detail["resetsAt"] = limit.resets_at_iso()
        detail["waits"] = limit.is_wait_target and usage_limit_policy.should_wait("claude", limit.limit_type)
    return detail


def usage_recovered(limit_type: str | None, since: float) -> bool:
    """同じアカウントの該当する利用枠が、再試行待ちに入った後の観測で上限未満に戻ったかを返す。  pyfltr: allow-comment

    窓はSDKの利用枠通知（`seven_day`など）と`/usage`の読取（`weekly_all`、モデル別の`weekly_scoped`など）で
    名前と範囲の書き方が異なるため、表示と同じ正規化で照合し、別モデルの窓と混同しない。
    再試行待ちに入った後の観測だけを根拠にし、使用率を測っていない観測は上限未満に数えない。
    動いているturnを無用に止めないためである。
    """
    if limit_type not in claude_usage_limit.REPORT_WINDOWS:
        return False
    target = claude_usage_limit.REPORT_WINDOWS[limit_type]
    account = usage_settings.read_metadata("claude").get("account", "local-claude")
    windows = [
        window
        for window in usage_observation.latest_windows("claude", account)
        if (normalized := config_usage.normalized_window(window))["window_id"] == target[0] and normalized["scope"] == target[1]
    ]
    latest = max(windows, key=lambda window: window.get("observed_at") or 0.0, default=None)
    if latest is None or (latest.get("observed_at") or 0.0) <= since or latest.get("rejected"):
        return False
    used = latest.get("used_percent")
    return isinstance(used, (int, float)) and used < 100.0


def resume_on_usage_recovery(session: SessionState, limit: claude_usage_limit.UsageLimitState) -> bool:
    """利用上限の再試行待ちで眠るturnを、利用枠の回復を観測した時点で同じ会話の再開へ回す。  pyfltr: allow-comment

    Claude Code本体は429の応答が示す解除予定時刻まで、APIを呼ばずにturnの中で待つ。
    解除予定時刻の待機（`UsageLimitWait`）を今の時刻へ繰り上げ、待機を持たない場合も同じ保留を作ると、
    保留の監視が既存の解除後の再開と同じ経路でCLIの待ちを止めて同じ会話を再開する。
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
    """再試行待ちの間に配送した追送を返す。CLIの待ちを止めると、配送キューに残った追送は読まれない。  pyfltr: allow-comment"""
    if session.usage_retry_since is None:
        return ()
    return session.followup_prompts[session.usage_retry_followups :]


def _record_usage_limit_error(session: SessionState, limit: claude_usage_limit.UsageLimitState, error: Any) -> None:
    http_status = error.get("apiErrorStatus") if isinstance(error, dict) else None
    previous = session.api_error or {}
    session.api_error = {
        **previous,
        "type": USAGE_LIMIT_ERROR_TYPE,
        "http_status": http_status if isinstance(http_status, int) else None,
        "first_at": previous.get("first_at") or session.usage_limit_first_at or utc_now(),
        "count": max(1, session.usage_limit_wait_count, previous.get("count", 0)),
        "limit_type": limit.limit_type,
        "resets_at": limit.resets_at_iso() or previous.get("retry_at"),
    }


def begin_auto_resume_wait(session: SessionState, result: dict[str, Any]) -> float | None:
    """終了時の結果を保留し、対象自身の上限を根拠に適用できる通知期限を返す。"""
    deadline = asyncio.get_running_loop().time() + AUTO_RESUME_DEADLINE_SECONDS
    session.hold_result(turn_state.BackgroundWait(result, deadline))
    return auto_resume_wait_deadline(session)


def release_auto_resume_hold(session: SessionState) -> bool:
    """次のturnの開始を観測した時点で、前のturnの自動再開待ちの保留を解除し、解除したかを返す。

    保留した結果は前のturnの待機表明であり、その待機期限は完了通知を待つ間だけに作用させる。
    通知で次のturnが始まった後も残すと、backendの待機ループとMCP層の常駐監視が期限の到来で
    実行中のturnより先に古い待機表明を公開する。次のturnの結果は、そのturnの`ResultMessage`で改めて保留か確定へ進む。
    バックグラウンドタスクと孫sessionの追跡、自動再開の消費の記録は、それぞれの寿命に従うため変えない。
    利用上限の解除待ちと過負荷の継続待ちは期限を持たず、MCP層が送る継続の処理で解除するため対象から外す。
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
