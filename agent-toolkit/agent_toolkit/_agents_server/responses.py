from __future__ import annotations

import asyncio
import contextvars
import datetime
import json
import logging
from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from agent_toolkit._agents_server import (
    codex_resume_state,
    delivery_records,
    handoff_next_action,
    manager_base,
    notice_inbox,
    record_paths,
    result_projection,
    result_types,
    retained_results,
    state,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.manager_base import PendingResume
from agent_toolkit._agents_server.state import (
    TERMINAL_STATUSES,
    ModelCandidate,
    RegistryResumeState,
    SessionResumeState,
    SessionState,
)
from agent_toolkit._atk import managed_temp as _managed_temp
from agent_toolkit._common import delivery_class, display_time, session_registry
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.runtime_identity import PublicIdentity, distinct_identities

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")
ABANDONED_RESUME: contextvars.ContextVar[tuple[PendingResume, int] | None] = contextvars.ContextVar(
    "abandoned_resume", default=None
)
"""呼び出し元が待たずに去った再開と、その要求の番号。配送管理表を再開の終了時に確定するために渡す。  pyfltr: allow-comment"""


def observed_session_identity(session_id: str) -> PublicIdentity | None:
    found = record_paths.find_session_record(session_id)
    if found is None or len(found.paths) != 1:
        return None
    entries: list[dict[str, Any]] = []
    try:
        with found.paths[0].open(encoding="utf-8") as stream:
            for raw in stream:
                if raw.strip():
                    value = json.loads(raw)
                    if isinstance(value, dict):
                        entries.append(value)
    except OSError, UnicodeError, json.JSONDecodeError:
        return None
    identities = distinct_identities(entries, found.engine)
    return identities[-1].public() if identities else None


UNKNOWN_SESSION_NEXT_ACTION = (
    "`list`で保持状態を確かめる。結果が必要なら`atk agents wait`を試し、無ければ検証済みの状態から新規に起動する"
)


EXPIRED_SESSION_NEXT_ACTION = (
    "継続不能とは扱わない。未回収の結果は`atk agents wait`で受領し、"
    "継続は同じ`session_id`へ`send_message`を送って暗黙に再開する"
)


SESSION_ID_NEXT_ACTION = "`start`の応答か`list`が返した`session_id`を指定する"


RUNNING_STOP_NEXT_ACTION = "中断が必要なら先に`kill`を発行し、終了を観測してから`stop`を再発行する"


_START_FAILED_NEXT_ACTION = "`atk agents wait`で終了時の結果の`error`を受領し、その案内に従う"


REPLY_NEXT_ACTIONS = {
    "reply_handoff_required": (
        "前任には未配送。handoff_fromとhandoff_record_onlyに元の入力をpromptとして添えて後任を起動し、"
        "後任の最初のturnへ届ける。"
        "起動応答を失ったら、前任のshowが返すhandoff_request_idでstart_statusを照会する。"
        "起動の処理が打ち切られた要求は、照会の時に後任の候補の状態からstartedかfailedへ確定する。"
        "pending・unknown（成否不明）の間は後任起動も配送も繰り返さない。"
        "交代のfailedを確認して再起動するときは、そのIDをhandoff_retry_failedで指定する"
    ),
    "reply_failed": "新しいturnを開始できなかった。`atk agents wait`で終了時の結果を受領して原因を確かめてから次の操作を選ぶ",
    "reply_duplicate": "同じ配送IDの指示は受理済みのため配送していない。再送せず、`atk agents wait`で結果を受け取る",
    "reply_ambiguous": f"turnの開始を確定できなかった。{delivery_class.UNCONFIRMED_REPLY_NEXT_ACTION}",
}


EXPIRED_KILL_NEXT_ACTION = "中断対象は無い。未回収の結果は`atk agents wait`で受領する"


class PublicSession(TypedDict):
    session_id: str
    status: result_types.ListedStatus
    engine: NotRequired[str]
    model: NotRequired[str | None]
    effort: NotRequired[str | None]
    seconds_since_activity: NotRequired[int]
    api_error: NotRequired[result_projection.ApiError]
    owner_server_instance: NotRequired[str]
    display_status: NotRequired[str]
    error: NotRequired[object]


class StartResponse(TypedDict):
    session_id: str
    status: result_types.SessionStatus
    label: str
    launch_identity: NotRequired[result_types.LaunchIdentity]
    observed_identity: NotRequired[None]
    root_session_id: NotRequired[str]
    launch_preference: NotRequired[object]
    warnings: NotRequired[list[str]]
    admission_wait_seconds: NotRequired[float]
    admission_limit: NotRequired[int]
    excluded_candidates: NotRequired[list[result_types.Candidate]]
    engine: NotRequired[str]
    model: NotRequired[str | None]
    effort: NotRequired[str | None]
    fast_mode: NotRequired[bool]
    next_action: NotRequired[str]
    persistence_warnings: NotRequired[list[dict[str, str]]]
    cwd: NotRequired[str]
    model_type: NotRequired[str | None]
    handoff_record_path: NotRequired[str]


class SendResponse(TypedDict):
    delivery: state.ResumeDelivery | Literal["steered", "queued", "reply_duplicate"]
    label: str
    warnings: NotRequired[list[str]]
    root_session_id: NotRequired[str]
    previous_result: NotRequired[dict[str, Any]]
    notices: NotRequired[list[dict[str, str]]]
    delivery_evidence: NotRequired[Mapping[str, object]]
    next_action: NotRequired[str]


class HandoffResponse(TypedDict):
    delivery: Literal["reply_handoff_required"]
    label: str
    handoff_from: str
    handoff_record_only: bool
    handoff_reason: str
    next_action: str


class ResumeResponse(TypedDict):
    delivery: state.ResumeDelivery
    label: str
    error: NotRequired[object]
    previous_result: NotRequired[state.PreviousResult]


class ListedSession(result_projection.Activity):
    session_id: str
    status: result_types.ListedStatus
    progress: str
    model_type: str | None
    launch_kind: state.LaunchKind
    label: str
    result_available: bool
    engine: str
    model: str | None
    effort: str | None
    turn_seq: int
    started_at: NotRequired[str]


class RecoveredResult(TypedDict):
    status: result_types.ResumeStatus
    recovery: Literal["result_unavailable"]


def listed_public_session(session: Mapping[str, Any]) -> PublicSession:
    public: PublicSession = {"session_id": session["session_id"], "status": session["status"]}
    for key in ("engine", "model", "effort"):
        if key in session:
            public[key] = session[key]
    if "seconds_since_activity" in session:
        public["seconds_since_activity"] = session["seconds_since_activity"]
    if "api_error" in session:
        public["api_error"] = session["api_error"]
    if "owner_server_instance" in session:
        public["owner_server_instance"] = session["owner_server_instance"]
    if session["status"] == "interrupted" and (error := session.get("error")):
        public["error"] = error
    return public


def public_start_response(response: Mapping[str, Any]) -> StartResponse:
    """起動の応答のうち委譲元へ公開する項目を返す。

    候補を切り替えて成立した起動だけが、除外した候補と採用した候補を加える。
    除外した候補のうち実際に作成したsessionは、その識別子も保持する。
    切り替えが起きない起動は`session_id`、`status`および起動したsessionが保持する担当名の`label`を返す。
    サーバーがroot sessionの識別子を保持する場合は`root_session_id`も加える。
    起動直後に失敗で終了した応答は、委譲元が状態値だけで次の行動を決められるよう`next_action`を加える。
    """
    public: StartResponse = {"session_id": response["session_id"], "status": response["status"], "label": response["label"]}
    if all(key in response for key in ("engine", "model", "effort")):
        public["launch_identity"] = {
            "engine": response["engine"],
            "model": response["model"],
            "effort": response["effort"],
            "source": "launch_candidate",
        }
        public["observed_identity"] = None
    if "root_session_id" in response:
        public["root_session_id"] = response["root_session_id"]
    if "launch_preference" in response:
        public["launch_preference"] = response["launch_preference"]
    if response.get("warnings"):
        public["warnings"] = response["warnings"]
    for key in ("admission_wait_seconds", "admission_limit"):
        # マシン全体の同時稼働数の上限で待たせた起動だけが持つ。依頼側が待ちの発生と時間を知るために公開する。
        if key in response:
            public[key] = response[key]
    if response.get("excluded_candidates"):
        public["excluded_candidates"] = response["excluded_candidates"]
        public["engine"] = response["engine"]
        public["model"] = response["model"]
        public["effort"] = response["effort"]
        if fast := state.fast_mode_fields(response.get("engine"), response.get("fast_mode")):
            public["fast_mode"] = fast["fast_mode"]
    if response["status"] == "failed":
        public["next_action"] = _START_FAILED_NEXT_ACTION
    if response.get("persistence_warnings"):
        public["persistence_warnings"] = response["persistence_warnings"]
        public["next_action"] = (
            "sessionは開始済みです。同じ`session_id`の`show`・`send_message`で状態確認と追送を行い、"
            "保存の失敗原因を解消してから`atk agents wait`で終了時の結果を受け取る。"
            "保存失敗だけを理由に新しい委譲先を起動しない"
        )
    return public


def public_send_message_response(response: Mapping[str, Any], *, recipient: str | None = None) -> dict[str, Any]:
    delivery, label = response["delivery"], response["label"]
    if delivery == "reply_handoff_required":
        handoff: HandoffResponse = {
            "delivery": delivery,
            "label": label,
            "handoff_from": response["handoff_from"],
            "handoff_record_only": response["handoff_record_only"],
            "handoff_reason": response["handoff_reason"],
            "next_action": REPLY_NEXT_ACTIONS["reply_handoff_required"],
        }
        return dict(handoff)
    public: SendResponse = {"delivery": delivery, "label": label}
    if response.get("warnings"):
        public["warnings"] = response["warnings"]
    if "root_session_id" in response:
        public["root_session_id"] = response["root_session_id"]
    previous_result = response.get("previous_result")
    if previous_result:
        public["previous_result"] = result_projection.concise_review_receipt(
            result_projection.public_result(previous_result), recipient
        )
    if response.get("notices"):
        public["notices"] = [result_projection.public_notice(notice) for notice in response["notices"]]
    if response.get("delivery_evidence"):
        public["delivery_evidence"] = response["delivery_evidence"]
    next_action = REPLY_NEXT_ACTIONS.get(delivery)
    if (response.get("delivery_evidence") or {}).get("mark") == "not_delivered":
        next_action = response["delivery_evidence"].get("next_action", delivery_records.RESEND_ACTION)
    error = response.get("error")
    if (
        delivery == "reply_failed"
        and isinstance(error, dict)
        and error.get("codexErrorInfo") == codex_resume_state.WRITER_CONFLICT
    ):
        next_action = codex_resume_state.WRITER_CONFLICT_NEXT_ACTION
    if delivery in {"reply_started", "steered", "queued"} and result_projection.is_finalized_wait_statement(
        public.get("previous_result", {})
    ):
        next_action = "追送は配送済み。同じ入力を再送せず、現在のturnの結果を`atk agents wait`で受け取る"
    if next_action is not None:
        public["next_action"] = next_action
    return dict(public)


PREVIOUS_RESULT_INLINE_LIMIT = 1000
"""`previous_result_body="path"`で保存先の参照へ置き換える本文の文字数の境界（超えた本文が対象）。  pyfltr: allow-comment"""


def refer_long_previous_result(public: dict[str, Any], session_id: str, recipient: str | None) -> dict[str, Any]:
    """長い`previous_result.agent_message`を`atk agents wait`と同じ保存先へ書き、応答には`agent_message_path`を残す。

    消費した結果は`atk agents wait`で再取得できないため、保存に失敗した場合は本文を応答に残す。  pyfltr: allow-comment
    """
    from agent_toolkit._agents_server import wait_output

    previous = public.get("previous_result")
    body = previous.get("agent_message") if isinstance(previous, dict) else None
    if not isinstance(previous, dict) or not isinstance(body, str) or len(body) <= PREVIOUS_RESULT_INLINE_LIMIT:
        return public
    try:
        path = wait_output.BodyFileWriter(recipient).write(session_id, body)
    except (_managed_temp.ManagedTempError, OSError) as error:
        _LOG.warning("previous_resultの本文を保存できないため応答に残す: session_id=%s: %s", session_id, error)
        return public
    referred = {key: value for key, value in previous.items() if key != "agent_message"}
    referred["agent_message_path"] = str(path)
    return {**public, "previous_result": referred}


def excluded_candidate_payload(
    excluded: Mapping[ModelCandidate, str],
    session_ids: Mapping[ModelCandidate, str] | None = None,
    resets: Mapping[ModelCandidate, datetime.datetime] | None = None,
) -> list[result_types.Candidate]:
    """除外した候補を応答の形にする。解除の時刻が分かる候補は`resets_at`（ISO 8601）を持つ。  pyfltr: allow-comment"""
    payload: list[result_types.Candidate] = []
    for (engine, model, effort), reason in sorted(excluded.items()):
        item: result_types.Candidate = {"engine": engine, "model": model, "effort": effort, "reason": reason}
        candidate = (engine, model, effort)
        if session_ids is not None and candidate in session_ids:
            item["session_id"] = session_ids[candidate]
        if resets is not None and candidate in resets:
            item["resets_at"] = resets[candidate].astimezone().isoformat()
        payload.append(item)
    return payload


def turn_elapsed_seconds(started_at_value: str | None) -> int | None:
    if started_at_value is None:
        return None
    try:
        started_at = datetime.datetime.fromisoformat(started_at_value)
    except ValueError:
        return None
    return max(0, int(datetime.datetime.now(tz=started_at.tzinfo).timestamp() - started_at.timestamp()))


class ManagerResponses(manager_base.ManagerBase):
    @staticmethod
    def _stopped_result_response(resume_state: SessionResumeState) -> dict[str, Any] | None:
        if resume_state.result_delivered or resume_state.status not in TERMINAL_STATUSES or resume_state.finalized_at is None:
            return None
        message: result_types.Message = {
            "status": resume_state.status,
            "agent_message": resume_state.agent_message,
        }
        if resume_state.error is not None and resume_state.error != "" and resume_state.error != {}:
            message["error"] = resume_state.error
        response = dict(message)
        next_action = handoff_next_action.result_next_action(
            {
                "session_id": resume_state.session_id,
                "engine": resume_state.engine,
                "model": resume_state.model,
                "effort": resume_state.effort,
                "model_type": resume_state.model_type,
                "turn_seq": resume_state.turn_seq,
                "model_output_observed": resume_state.model_output_observed,
                "excluded_candidates": excluded_candidate_payload(dict.fromkeys(resume_state.excluded_candidates, "")),
                **response,
            }
        )
        if next_action is not None:
            response = result_projection.append_result_next_action(response, next_action)
        return result_projection.with_result_next_action(response, resume_state.label)

    @staticmethod
    def _recovered_result_response(resume_state: SessionResumeState) -> dict[str, Any]:
        result: RecoveredResult = {"status": resume_state.status, "recovery": "result_unavailable"}
        return dict(result)

    @staticmethod
    def _listed_session(
        session: SessionState | SessionResumeState,
        *,
        status: result_types.ListedStatus,
        progress: str,
        result_available: bool,
    ) -> dict[str, Any]:
        label = session.label
        if len(label) > 100:
            label = f"{label[:100]}…"
        listed: ListedSession = {
            "session_id": session.session_id,
            "status": status,
            "progress": progress,
            "model_type": session.model_type,
            "launch_kind": session.launch_kind,
            "label": label,
            "result_available": result_available,
            "engine": session.engine,
            "model": session.model,
            "effort": session.effort,
            "turn_seq": session.turn_seq,
        }
        if session.started_at is not None:
            listed["started_at"] = session.started_at
        activity = result_projection.activity_projection(
            updated_at=session.updated_at,
            output_updated_at=session.output_updated_at,
            started_at=session.started_at,
            api_error=getattr(session, "api_error", None) if status == "running" else None,
        )
        return {**listed, **activity}

    @staticmethod
    async def _unresolved_session_error(
        session_id: str,
        *,
        label: str,
        resolution: session_registry.SessionResolution | None = None,
    ) -> ActionableError:
        try:
            parsed = UUID(session_id)
        except ValueError:
            parsed = None
        if parsed is None or str(parsed) != session_id.lower():
            return delivery_class.mark(
                ActionableError(
                    Check.MISTAKE.explain(f"{label} identifier scheme mismatch: {session_id}; expected UUID"),
                    next_action=SESSION_ID_NEXT_ACTION,
                ),
                delivery_class.REJECTED,
            )
        if resolution is None:
            resolution = await run_file_operation(session_registry.resolve, session_id)
        if resolution.state is session_registry.Resolution.RELEASED:
            reason = "retention expired" if resolution.released_reason == "retention_expired" else "stopped"
            message = (
                f"unknown {label}: {session_id}; released by the owning agents_server ({reason}, "
                f"{display_time.format_display_iso(resolution.released_at or '')}); "
                "its result is no longer retained"
            )
            if resolution.interrupted_turns:
                turns = result_projection.interrupted_turns_projection(resolution.interrupted_turns)
                message += "; interrupted_turns=" + json.dumps(turns, ensure_ascii=False)
            return delivery_class.mark(
                ActionableError(Check.MISTAKE.explain(message), next_action=UNKNOWN_SESSION_NEXT_ACTION),
                delivery_class.REJECTED,
            )
        return delivery_class.mark(
            ActionableError(
                Check.MISTAKE.explain(
                    f"unknown {label}: {session_id}; no agents_server on this host has a record of this session"
                ),
                next_action=UNKNOWN_SESSION_NEXT_ACTION,
            ),
            delivery_class.REJECTED,
        )

    async def _read_notices(self, session_id: str) -> list[notice_inbox.PendingNotice]:
        if self._status_writer is None:
            return []
        return await self._status_writer.read_notices_async(session_id)

    async def _result_response_async(
        self, session: SessionState, *, include_progress: bool = True, include_result: bool = True
    ) -> dict[str, Any]:
        identity = (
            await run_file_operation(observed_session_identity, session.session_id)
            if include_result and session.terminal
            else None
        )
        return self._result_response(
            session,
            include_progress=include_progress,
            include_result=include_result,
            observed_identity=identity,
            identity_read=True,
        )

    @staticmethod
    def _deliver_notices(response: dict[str, Any], pending: list[notice_inbox.PendingNotice]) -> dict[str, Any]:
        if notices := notice_inbox.consume_notices(pending):
            response["notices"] = notices
        return response

    @staticmethod
    def _result_response(
        session: SessionState,
        *,
        include_progress: bool = True,
        include_result: bool = True,
        observed_identity: PublicIdentity | None = None,
        identity_read: bool = False,
    ) -> dict[str, Any]:
        response: result_types.PublicStatus = session.public_status(include_result=include_result and session.result_available)
        if not include_result and session.result_available:
            response = {"status": "expired"} if session.result_delivered else {"status": "running", "progress": ""}
        if response.get("status") in TERMINAL_STATUSES:
            response["launch_identity"] = {
                "engine": session.engine,
                "model": session.model,
                "effort": session.effort,
                "source": "launch_candidate",
            }
            response["observed_identity"] = (
                observed_identity if identity_read else observed_session_identity(session.session_id)
            )
        if session.switched_from_candidates and response.get("status") in TERMINAL_STATUSES:
            response["excluded_candidates"] = session.switched_from_candidates
        if response.get("status") == "running":
            elapsed_seconds = turn_elapsed_seconds(session.started_at)
            if elapsed_seconds is not None:
                response["elapsed_seconds"] = elapsed_seconds
        if not include_progress:
            response.pop("progress", None)
            response.pop("elapsed_seconds", None)
        next_action = handoff_next_action.result_next_action(
            {
                "session_id": session.session_id,
                "engine": session.engine,
                "turn_seq": session.turn_seq,
                "model_output_observed": session.model_output_observed,
                **response,
            }
        )
        if next_action is not None:
            return result_projection.append_result_next_action(dict(response), next_action)
        return dict(response)

    async def _claim_resume_result(
        self, resume_state: SessionResumeState, response: dict[str, Any], *, collector: str
    ) -> dict[str, Any] | None:
        """退避元の違いによらず、同じturnの排他回収に成功した本文だけを返す。"""
        session_id = resume_state.session_id
        if isinstance(resume_state, RegistryResumeState) and resume_state.result_root_session_id is not None:
            claimed, error = await retained_results.take_for_response(
                resume_state.result_root_session_id,
                session_id,
                resume_state.result_owner_status_file,
                expected_turn_seq=resume_state.turn_seq,
                expected_finalized_at=resume_state.finalized_at,
                collector=collector,
                state_root=self._status_writer.state_root if self._status_writer is not None else None,
            )
            if error is not None:
                raise ActionableError(
                    f"保存済みの子の結果を回収できない: {session_id}: {error}",
                    next_action="結果ファイルの読み取り権限と内容を確認し、同じwaitを再実行する",
                )
            return None if claimed is None else {**response, **claimed}
        if self._status_writer is not None:
            await self._status_writer.retain_result_async(resume_state)
            claimed, error = await self._status_writer.take_result_async(
                session_id,
                collector=collector,
                expected_turn_seq=resume_state.turn_seq,
                expected_finalized_at=resume_state.finalized_at,
            )
            if error is not None:
                raise ActionableError(
                    f"保存済みの子の結果を回収できない: {session_id}: {error}",
                    next_action="結果ファイルの読み取り権限と内容を確認し、同じwaitを再実行する",
                )
            return None if claimed is None else response
        return response

    async def _resume_response(self, pending: PendingResume, ticket: int) -> dict[str, Any]:
        try:
            session = await asyncio.shield(pending.task)
        except asyncio.CancelledError:
            pending.prompt.cancel(ticket)
            ABANDONED_RESUME.set((pending, ticket))
            raise
        except Exception:
            if not pending.prompt.before_send_error:
                raise
            failure: ResumeResponse = {
                "delivery": "reply_failed",
                "label": pending.state.label,
                "error": pending.prompt.before_send_error,
            }
            return dict(failure)
        delivery = pending.prompt.delivery
        response: ResumeResponse = {"delivery": delivery, "label": session.label}
        if delivery == "reply_failed" and isinstance(session.error, dict) and session.error.get("requestNotSent") is True:
            response["error"] = {"requestNotSent": True}
        if delivery == "reply_failed" and pending.prompt.before_send_error:
            response["error"] = pending.prompt.before_send_error
        if (
            delivery == "reply_failed"
            and isinstance(session.error, dict)
            and session.error.get("codexErrorInfo") == codex_resume_state.WRITER_CONFLICT
        ):
            response["error"] = {"codexErrorInfo": codex_resume_state.WRITER_CONFLICT}
        previous_result = pending.take_previous_result()
        if previous_result:
            response["previous_result"] = state.PreviousResult(previous_result, pending.state)
        admitted = dict(response)
        admitted.update(vars(self).get("_admission_wait_fields", {}).pop(session.session_id, {}))
        return admitted
