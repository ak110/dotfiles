from __future__ import annotations

import asyncio
import copy
import dataclasses
import datetime
import logging
import math
import time
from collections.abc import Callable, Iterable
from typing import Any, TypedDict, cast

from agent_toolkit._agents_server import (
    api_credits,
    configured_model,
    connection_plan,
    result_contract,
    result_projection,
    state_publication,
    turn_state,
)
from agent_toolkit._agents_server.result_projection import nonempty_error
from agent_toolkit._agents_server.state import SessionState, local_now
from agent_toolkit._atk import claude_connection, claude_connection_plan, config_usage, usage_limit_policy
from agent_toolkit._common import (
    claude_usage_limit,
    connection_limit,
    payg_spending,
    quota_failure,
    quota_recovery,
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
# 完了通知の配送と再開ターンの開始に要する時間の余裕を上限へ加える。 pyfltr: allow-comment(判断の理由)
AUTO_RESUME_DEADLINE_SECONDS = CLAUDE_BACKGROUND_BASH_MAX_SECONDS + 600.0


UNFINISHED_BACKGROUND_TASKS_KEY = "unfinishedBackgroundTasks"


STOPPED_BACKGROUND_TASKS_KEY = "stoppedBackgroundTasks"


UNOBSERVED_SESSIONS_KEY = "unobservedSessions"


# 直後の再送では過負荷が解けなかった観測があるため待機を置き、間隔を広げる。 pyfltr: allow-comment(判断の理由)
OVERLOAD_RESUME_DELAYS_SECONDS = (15.0, 30.0, 60.0)


OVERLOAD_ERROR_INFO = "serverOverloaded"


USAGE_LIMIT_ERROR_TYPE = turn_state.USAGE_LIMIT_ERROR_TYPE


WAITING_CHECK_SECONDS = 60.0


CHILD_RESULT_GRACE_SECONDS = 180.0
"""先に終わった子の結果を、残りの子を待たずに渡すまでの猶予。

再開のたびに会話の読み直しの費用がかかるため、続けて終わる子を1回にまとめる。circeの2026年12月24日から27日の
記録では、3分なら増える再開が4日で18回に収まり、放置を多い日で175分減らせた。
pyfltr: allow-comment(判断の理由)
"""


CONNECTION_FAILURE_NOTICE = (
    "直前のターンは接続の失敗で止まったため、接続先を切り替えて同じ会話を再開した。"
    "この会話に残っている操作と成果物が実際の進み具合である。それを確かめて残る作業を続け、所定の返却形式を返してください。"
    "この会話に操作と成果物が残っていなければ、依頼を最初から実行してください。"
    "接続の切替と最初からの実行は想定外事象として報告しないでください。"
)


RECOVERED_BELOW_PERCENT = 95.0
"""上限に達した枠が回復したとみなす使用率の境目。

拒否より先に始まった応答の通知は、拒否の後に99%などの値で届く。100%未満を回復とすると、待つ会話を起こしてまた拒否される。
枠のリセットでは使用率が0%の近くへ戻るため、解除予定が変わらない早いリセットもこの値で見分けられる。
pyfltr: allow-comment(判断の理由)
"""


RECOVERY_FRESH_SECONDS = claude_connection_plan.CHECK_SECONDS / 2
"""点検の間隔と同じにすると、前の点検で取った観測をまだ新しいとみなし、1回おきにしか取り直さない。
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
    """CLIは`session_state_changed`の`idle`を、保留した結果の送出と背景エージェントの待機を終えて次のターンが発生しないと
    確定した時点で発行する（Claude Code 2.1.289のスキーマ記述「authoritative turn-over signal」）。
    ターンの終了前にキューへ入った完了通知は、`ResultMessage`の後に`idle`を送らず次のターンを開始させるため、
    `ResultMessage`の受信時点の最新の報告は`running`のままとなる。 pyfltr: allow-comment(外部制約)
    """
    return session.cli_turn_state is not None and session.cli_turn_state != "idle"


def has_pending_auto_resume_targets(session: SessionState) -> bool:
    """自動再開が追跡する子セッション、Codexの子スレッド、ClaudeタスクまたはCLIの次のターンが残るかを返す。

    Claude・CodexのバックエンドとMCP層は、開始、解除、再開の全条件で本述語だけを使う。
    追跡集合（`live_tasks`・`children`）だけでは、Stopフックの実行中などターンの最終応答から
    `ResultMessage`までの間にバックグラウンドタスクが終わった場合を判別できない。その完了通知で集合は空になるが、
    CLIは`ResultMessage`の後に完了通知の再開ターンを開始する。このためCLIのターン状態の報告も判定へ加える。
    一方、シェルのバックグラウンドタスクが動いている間もCLIは`idle`を報告するため、追跡集合も残す。
    観測したホストのバージョンと順序は`docs/development/audit-records-agents-server.md`
    「agent-toolkit/agent_toolkit/_agents_server/claude.py：結果の保留とターン状態の報告：2026年10月4日」にある。
    pyfltr: allow-comment(判断の理由)
    """
    return bool(
        session.live_tasks or session.children.working or session.codex_live_subagent_thread_ids
    ) or cli_turn_may_continue(session)


def holds_turn_result(session: SessionState, message: object = None) -> bool:
    """`message`は、まだ会話へ写していないターンの応答。 pyfltr: allow-comment(連動先)"""
    return bool(session.read_children(message).ended) or has_pending_auto_resume_targets(session)


def holds_ended_turn(
    session: SessionState, result: dict[str, Any], unavailable_reason: Callable[[SessionState], str | None]
) -> bool:
    """`result`は、まだ会話へ写していなくてよい。
    起動の候補を選び終える前に、起動側が候補の問題とみなす失敗は、子が残っていても保留せずに次の候補へ譲る。
    pyfltr: allow-comment(判断の理由)
    """
    if not session.candidate_settled:
        ended = copy.copy(session)
        ended.status, ended.error = result["status"], result["error"]
        if unavailable_reason(ended) is not None:
            return False
    return holds_turn_result(session, result["agent_message"])


def is_background_completion_wait(session: SessionState) -> bool:
    return isinstance(session.hold, turn_state.BackgroundWait)


def waits_only_for_children(session: SessionState) -> bool:
    """検査などほかのタスクが動くか、CLIが次のターンを始めうる間は偽を返す。
    CLIが最後に手を空けた後に届いた追送は、まだ読まれていない。
    止めると失われるため、読み終えるまで偽を返す。 pyfltr: allow-comment(判断の理由)
    """
    return (
        is_background_completion_wait(session)
        and bool(session.live_tasks or session.children.working)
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
    return isinstance(session.hold, turn_state.BackgroundWait | turn_state.ResultContractWait | turn_state.RepeatedOutputWait)


def reopens_engine(session: SessionState) -> bool:
    return isinstance(session.hold, turn_state.UsageLimitWait | turn_state.ClaudeConnectionWait | turn_state.RepeatedOutputWait)


def auto_resume_wait_deadline(session: SessionState) -> float | None:
    """子セッション・Codexの子スレッド・Claude背景エージェントの寿命にはBashの上限を適用できない。
    pyfltr: allow-comment(判断の理由)
    """
    if session.children.working or session.codex_live_subagent_thread_ids:
        session.set_background_deadline(None)
        return None
    if any(task.task_type != "local_bash" for task in session.live_tasks.values()):
        session.set_background_deadline(None)
        return None
    if not session.live_tasks and cli_turn_may_continue(session):
        session.set_background_deadline(None)
        return None
    return session.auto_resume_deadline


def leaves_only_background_shells(session: SessionState) -> bool:
    """保留した結果が完了の返却で、残るのが担当自身の裏のシェルの処理だけかを返す。

    子や`Agent`の結果は、担当が受け取ってから返す必要がある。CLIが次のターンを始めうる間は、その結果の通知か、
    まだ読まれていない追送がキューに残ることがある。このため、どれかに当たる時は偽とする。
    pyfltr: allow-comment(判断の理由)
    """
    result = session.pending_result
    return (
        result is not None
        and result["status"] == "completed"
        and is_background_completion_wait(session)
        and not cli_turn_may_continue(session)
        and bool(session.live_tasks)
        and all(task.task_type == "local_bash" and not task.waits_for_children for task in session.live_tasks.values())
        and not (session.children.working or session.children.ended)
        and result_contract.declares_completion(session, result.get("agent_message"))
    )


def is_final_response_with_unobserved_children(session: SessionState) -> bool:
    result = session.pending_result
    return bool(
        result is not None
        and is_background_completion_wait(session)
        and result["status"] == "completed"
        and isinstance(message := result.get("agent_message"), str)
        and message.strip()
        and result_contract.wait_statement_target(message) is None
        and (session.children.working or session.children.ended)
        and not session.live_tasks
        and not session.codex_live_subagent_thread_ids
        and not session.codex_terminal_subagent_thread_ids
        and not (session.codex_self_message_observed and not session.codex_self_message_repair_consumed)
    )


def ends_without_child_results(session: SessionState) -> bool:
    """最終の結果を返した担当を、子の結果を渡さずに終えてよいかを返す。

    動いている子だけが残る時は終える。終わった子がいれば、担当が結果を別の方法で読んでいても、先に渡して受領済みにする。
    交代の返却は同じ会話を続けないため、終わった子の結果も後任が受け取る。 pyfltr: allow-comment(判断の理由)
    """
    return is_final_response_with_unobserved_children(session) and (
        not session.children.ended
        or session.pending_result is not None
        and result_projection.has_context_handoff(session.pending_result["agent_message"])
    )


class HeldResultTakenError(RuntimeError):
    pass


def claim_hold(session: SessionState) -> None:
    """送信が排他を取った後に呼ぶ。待つ間に、中断か先に届いた追送が会話を進めていることがある。
    結果を渡していない子は、終わった子も次のターンへ引き継ぎ、そのターンの終わりに渡す。
    子を待つ保留からの自動再開は、終わった子の結果を自分で渡すため、動いている子だけを引き継ぐ。
    pyfltr: allow-comment(判断の理由)
    """
    resume = turn_state.AUTO_RESUME.get()
    if resume is not None and (
        resume.cancelled or session.turn_seq != resume.turn_seq or session.pending_result is not resume.result
    ):
        raise HeldResultTakenError(session.session_id)
    session.carried_child_session_ids.clear()
    if session.hold is not None:
        session.carried_child_session_ids |= session.live_child_session_ids
        if resume is None or not is_background_completion_wait(session):
            session.carried_child_session_ids |= session.terminal_child_session_ids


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
    if leaves_only_background_shells(session):
        unfinished_tasks = set[str]()
        stopped = _task_lines(session)
    else:
        unfinished_tasks, stopped = set(session.live_tasks), set[str]()
    unobserved = set(session.children.working) | set(session.codex_live_subagent_thread_ids) | set(unobserved_sessions)
    if final_response:
        unobserved.update(session.children.ended)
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
    _merge_error_identifiers(session, STOPPED_BACKGROUND_TASKS_KEY, stopped)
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
    details = connection_plan.failure_details(session)
    return {
        "connectionFailures": {kind: session.claude_blocks[kind].text for kind in details},
        quota_failure.CONNECTION_DETAILS_KEY: {
            kind: {
                **detail,
                "waits": detail["waits"] and usage_limit_policy.should_wait("claude", detail.get("limitType")),
            }
            for kind, detail in details.items()
        },
    }


def begin_usage_limit_wait(session: SessionState, result: dict[str, Any]) -> bool:
    if session.interrupt_requested:
        return False
    limit = session.usage_limit
    failure = result.get("error")
    failure_text = str(result.get("error", "")) + str(result.get("agent_message", ""))
    credit_shortage = api_credits.is_credit_shortage(failure_text)
    current = connection_plan.current_kind(session)
    api = current in claude_connection.API_KINDS or current == "api"
    credit_error = api and (credit_shortage or "usage limit" in failure_text.casefold())
    auth_error = (not session.availability_checked or api) and quota_failure.authentication(failure)
    if result.get("status") != "failed" or not (auth_error or credit_error or limit is not None and limit.is_wait_target):
        clear_usage_limit_wait(session)
        return False
    reason: quota_failure.ConnectionReason = (
        "authentication" if auth_error else "api_credits" if credit_error else "usage_limit"
    )
    if current == "credits" and credit_shortage:
        api_credits.record_shortage("claude", source=session.claude_credit_source)
    _LOG.info("claude_connection_failed session_id=%s connection=%s phase=turn reason=%s", session.session_id, current, reason)
    if current == "inherit" and auth_error:
        return False
    text = str(failure or result.get("agent_message") or "利用不能")
    block = claude_connection_plan.refused(current, reason, time.time(), limit=limit, error=failure, text=text)
    session.claude_blocks[current] = block
    decision = connection_plan.plan(session, observe=False)
    if isinstance(decision, claude_connection_plan.Move):
        _LOG.info(
            "claude_api_switch session_id=%s previous=%s selected=%s reason=%s limit_type=%s",
            session.session_id,
            current,
            decision.connection.kind,
            reason,
            block.limit.limit_type if block.limit else "credits",
        )
    return apply_decision(session, result, decision)


def apply_decision(session: SessionState, result: dict[str, Any], decision: claude_connection_plan.Decision) -> bool:
    cause = result.get("error")
    match decision:
        case claude_connection_plan.Stay():
            raise AssertionError("失敗した接続を、使える接続と判定した")
        case claude_connection_plan.Move(connection=selected):
            if session.usage_limit is not None and session.usage_limit.is_wait_target:
                _record_usage_limit_error(session, session.usage_limit, cause)
            begin_connection_switch(session, selected, result)
            return True
        case claude_connection_plan.Wait() | claude_connection_plan.HandOff():
            if decision.kind != connection_plan.current_kind(session):
                kind = cast(claude_connection.ConnectionKind, decision.kind)
                connection_plan.use(session, claude_connection.Connection(kind))
                session.usage_limit = decision.block.limit
            if isinstance(decision, claude_connection_plan.HandOff):
                clear_usage_limit_wait(session)
                result["error"] = candidate_handoff(session, decision.block, cause)
                return False
            _hold_until_release(session, result, decision)
            return True
        case claude_connection_plan.Fail():
            described = claude_connection_plan.describe(session.claude_blocks, time.time())
            result["error"] = {
                "message": "Claude接続候補が全て不成立。APIの残高とサブスクリプションの利用枠を確認する。"
                + "; ".join(dict.fromkeys((*decision.diagnostics, decision.payg_reason)))
                + f"。試した接続: {described}",
                "cause": cause,
                **_connection_failure_fields(session),
            }
            return False


def record_connection_wait(session: SessionState, wait: claude_connection_plan.Wait) -> None:
    assert wait.block.retry_at is not None
    limit = claude_usage_limit.UsageLimitState("rejected", "api_credits", math.ceil(wait.block.retry_at))
    _record_usage_limit_error(session, limit, None, payg_reason=wait.payg_reason)
    state_publication.notify_touch_listeners(session)


def begin_connection_switch(session: SessionState, selected: claude_connection.Connection, result: dict[str, Any]) -> None:
    connection_plan.use(session, selected)
    session.hold_result(turn_state.ClaudeConnectionWait(result))
    state_publication.notify_touch_listeners(session)


def candidate_handoff(
    session: SessionState, block: claude_connection_plan.Block, cause: Any
) -> configured_model.ChangedModelError:
    assert block.limit is not None
    _LOG.info("claude_limit_handoff session_id=%s limit_type=%s", session.session_id, block.limit.limit_type)
    message = cause.get("message") if isinstance(cause, dict) else cause
    error: configured_model.ChangedModelError = {
        "message": "利用上限で拒否され、期間配分の方針が解除を待たないため、別の候補の後任へ引き継ぐ"
        + (f"（{message}）" if message else ""),
        "apiErrorStatus": 429,
        "configuredModelChanged": True,
        "usageLimit": {"type": block.limit.limit_type, "resetsAt": block.limit.resets_at_iso()},
    }
    return cast(configured_model.ChangedModelError, {**error, **_connection_failure_fields(session)})


def _hold_until_release(session: SessionState, result: dict[str, Any], wait: claude_connection_plan.Wait) -> None:
    now = time.time()
    retry_at = wait.block.retry_at
    assert retry_at is not None
    limit = wait.block.limit or claude_usage_limit.UsageLimitState("rejected", "api_credits", math.ceil(retry_at))
    original = result.get("error")
    error: dict[str, Any] = (
        dict(original) if isinstance(original, dict) else {"message": str(original or "Claude usage limit reached")}
    )
    error["usageLimit"] = {"type": limit.limit_type, "resetsAt": limit.resets_at_iso()}
    loop_now = asyncio.get_running_loop().time()
    session.hold_result(turn_state.UsageLimitWait({**result, "error": error}, loop_now + max(0.0, retry_at - now), loop_now))
    session.advance_usage_limit_retry()
    _record_usage_limit_error(session, limit, error, payg_reason=wait.payg_reason)
    schedule_check(session)


def schedule_check(session: SessionState) -> None:
    hold = session.hold
    assert isinstance(hold, turn_state.UsageLimitWait)
    delay = claude_connection_plan.CHECK_SECONDS
    session.hold_result(dataclasses.replace(hold, check_at=asyncio.get_running_loop().time() + delay))
    error = session.api_error or {}
    error.pop("payg_check_at", None)
    if session.claude_connection == "subscription" and connection_limit.current() is None:
        payg = session.claude_blocks.get("payg")
        next_try = time.time() + delay if payg is None or payg.retry_at is None else max(time.time() + delay, payg.retry_at)
        error["payg_check_at"] = datetime.datetime.fromtimestamp(next_try).astimezone().isoformat(timespec="seconds")
    state_publication.notify_touch_listeners(session)


def hold_after_payg_refusal(session: SessionState, turn: HeldTurn, refusal: payg_spending.Refused) -> bool:
    if session.interrupt_requested:
        return False
    session.claude_blocks["payg"] = claude_connection_plan.refused("payg", "payg_budget", time.time(), text=str(refusal))
    decision = connection_plan.plan(session, observe=False)
    if isinstance(decision, claude_connection_plan.HandOff):
        # 引き継ぐ前のCLIの停止を確かめる処理は、待ちの間の点検だけが持つ。 pyfltr: allow-comment(判断の理由)
        decision = claude_connection_plan.Wait(decision.kind, decision.block, str(refusal))
    if isinstance(decision, claude_connection_plan.Fail | claude_connection_plan.Stay):
        return False
    turn.restore(session)
    return apply_decision(session, turn.hold.result, decision)


def usage_recovery(limit_type: str | None, since: float) -> quota_recovery.Verdict:
    """窓はSDKの利用枠通知（`seven_day`など）と`/usage`の読取（`weekly_all`、モデル別の`weekly_scoped`など）で名前と範囲
    の書き方が異なるため、表示と同じ正規化で照合し、別モデルの窓と混同しない。
    待ちに入った後の観測だけを根拠にする。
    動いているターンを無用に止めないためである。
    使用率も拒否も示さない観測は読まない。
    5時間枠の通知は使用率を持たないことが多く、数えると、直前の`/usage`が示した回復を隠す。
    pyfltr: allow-comment(外部制約)
    """
    unused = quota_recovery.Expiry.UNUSED
    kinds = {"five_hour": quota_recovery.Expiry.RECOVERED, "seven_day": unused} if limit_type is None else {limit_type: unused}
    windows = tuple(
        quota_recovery.window(
            kind,
            latest.get("used_percent"),
            latest.get("resets_at"),
            latest.get("observed_at"),
            expiry,
            rejected=latest.get("rejected"),
        )
        for kind, expiry in kinds.items()
        if (latest := _latest_window(kind)) is not None
    )
    return quota_recovery.judge(
        quota_recovery.Refusal("claude", since, limit_type=limit_type),
        quota_recovery.Observation("claude", windows),
        quota_recovery.Rules(recovered_below=RECOVERED_BELOW_PERCENT, recheck_seconds=RECOVERY_FRESH_SECONDS),
        now=time.time(),
    )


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
    """Claude Code本体は429の応答が示す解除予定時刻まで、APIを呼ばずにターンの中で待つ。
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
    connection_plan.release(session, connection_plan.current_kind(session))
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
            for kind, detail in connection_plan.failure_details(session).items()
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
    session.hold_result(turn_state.BackgroundWait(result, deadline, children_only=not session.live_tasks))
    return auto_resume_wait_deadline(session)


def hold_turn_for_children(session: SessionState) -> None:
    begin_auto_resume_wait(session, {"status": session.status, "agent_message": session.agent_message, "error": session.error})
    session.status = "running"


def release_auto_resume_hold(session: SessionState) -> bool:
    """次のターンの開始を観測した時点で、前のターンの自動再開待ちの保留を解除し、解除したかを返す。
    保留した結果は前のターンの待機表明であり、その待機期限は完了通知を待つ間だけに作用させる。
    通知で次のターンが始まった後も残すと、バックエンドの待機ループとMCP層の常駐監視が期限の到来で実行中のターンより先に古い待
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


def _task_lines(session: SessionState) -> set[str]:
    return {f"{task_id}: {' '.join(task.description.split())}" for task_id, task in session.live_tasks.items()}


def record_stopped_tasks(session: SessionState) -> None:
    _merge_error_identifiers(session, STOPPED_BACKGROUND_TASKS_KEY, _task_lines(session))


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
