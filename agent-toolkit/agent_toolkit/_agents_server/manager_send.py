from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import logging
import pathlib
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

from agent_toolkit._agents_server import (
    admission,
    codex_resume_state,
    delivery_records,
    launch_requests,
    manager_start,
    manager_types,
    responses,
    result_projection,
    retained_results,
    session_handoff,
    state,
    subagent_contract,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.input_validation import validate_prompt
from agent_toolkit._agents_server.launch_requests import wrap_delivery_body
from agent_toolkit._agents_server.launch_requests_preflight import require_working_directory
from agent_toolkit._agents_server.manager_base import PendingResume
from agent_toolkit._agents_server.service_forward_delivery import DEFAULT_SEND_MESSAGE_TIMEOUT
from agent_toolkit._agents_server.session_errors import (
    ActionableTimeoutError,
    AdmissionWaitCancelled,
    SessionOwnerGoneError,
)
from agent_toolkit._agents_server.state import (
    SessionResumeState,
    SessionState,
)
from agent_toolkit._agents_server.state_resume import NEW_INSTRUCTION, TicketOutcome
from agent_toolkit._atk import lane_workers
from agent_toolkit._common import (
    delivery_class,
    display_time,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")
_REPLY_AT_TIMEOUT: contextvars.ContextVar[manager_types.Delivered | None] = contextvars.ContextVar(
    "reply_at_timeout", default=None
)


REPLY_DELIVERIES = frozenset({"reply_started", "reply_failed", "reply_ambiguous"})


class ManagerSend(manager_start.ManagerStart):
    async def send_message(
        self,
        session_id: str,
        prompt: str | None = None,
        timeout: float = DEFAULT_SEND_MESSAGE_TIMEOUT,
        *,
        instruction: str | None = None,
        extra_params: Mapping[str, str] | None = None,
        contract_changes: Mapping[str, str] | None = None,
        supplement: str | None = None,
        new_assignment: bool = False,
        delivery_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise delivery_class.mark(
                ActionableError(
                    Check.MISTAKE.explain("timeout must be positive"),
                    next_action="`timeout`を省略して270秒で待つか、正の秒数を指定する",
                ),
                delivery_class.REJECTED,
            )
        wake = delivery_class.wake_attempt(delivery_id) if delivery_id else None
        if delivery_id and wake and (known := self._deliveries().reserve(session_id, delivery_id, attempt=wake)):
            return dict(self._known_delivery(known, self.sessions.get(session_id), session_id, delivery_id))
        if session_id in self._force_stopping:
            if delivery_id and wake:
                self._deliveries().not_delivered(session_id, delivery_id, wake)
            raise delivery_class.mark(
                ActionableError(
                    Check.OWNER.explain("強制停止の処理中です。追送は未配送です"),
                    next_action="停止の結果を確認してから追送する",
                ),
                delivery_class.RESENDABLE,
            )
        task = asyncio.current_task()
        assert task is not None
        sends = self._active_sends.setdefault(session_id, set())
        sends.add(task)
        before = self.sessions.get(session_id)
        prior_turn = None if before is None else before.turn_seq
        reply_token = _REPLY_AT_TIMEOUT.set(None)
        attempt = wake or (uuid.uuid4().hex if delivery_id is not None else None)
        try:
            async with asyncio.timeout(float(timeout)):
                return dict(
                    await self._send_message_response(
                        session_id,
                        prompt,
                        instruction,
                        extra_params,
                        contract_changes,
                        supplement,
                        new_assignment,
                        delivery_id,
                        attempt,
                    )
                )
        except TimeoutError as exc:
            if (reply := _REPLY_AT_TIMEOUT.get()) is not None and reply["delivery"] != "reply_ambiguous":
                return {
                    **reply,
                    "warnings": [
                        {
                            "scope": "post-delivery",
                            "message": (
                                "配送結果は確定したが、後処理の状態は未確定です。"
                                "追加の結果が必要なら`show`で対象を確認してください。"
                            ),
                        }
                    ],
                }
            if isinstance(exc.__cause__, AdmissionWaitCancelled):
                if delivery_id is not None and attempt is not None:
                    self._deliveries().record_before_admission(session_id, delivery_id, attempt)
                raise delivery_class.mark(
                    ActionableTimeoutError(
                        f"send_message timed out: {session_id}; message was not delivered (waiting for a slot)",
                        next_action="同じ内容で`send_message`を再送できる。起動枠の待ちが続く場合は`timeout`を延ばす",
                    ),
                    delivery_class.RESENDABLE,
                ) from exc
            raise delivery_class.mark(
                delivery_records.undetermined_timeout(session_id, delivery_id), delivery_class.UNDETERMINED
            ) from exc
        except admission.CallerGone as exc:
            if delivery_id is not None and attempt is not None:
                self._deliveries().record_before_admission(session_id, delivery_id, attempt)
            raise delivery_class.mark(
                ActionableError(
                    f"send_message cancelled: {session_id}; message was not delivered (caller left while waiting for a slot)",
                    next_action="同じ内容で`send_message`を再送できる",
                ),
                delivery_class.RESENDABLE,
            ) from exc
        except asyncio.CancelledError:
            if session_id not in self._force_stopping:
                raise
            interrupted = self.sessions.get(session_id)
            if (
                interrupted is not None
                and interrupted.engine == "codex"
                and (interrupted.turn_start_ambiguous or interrupted.turn_seq != prior_turn)
            ):
                raise delivery_class.mark(
                    ActionableError(
                        "強制停止により追送の受理を確定できません",
                        next_action=responses.REPLY_NEXT_ACTIONS["reply_ambiguous"],
                    ),
                    delivery_class.UNDETERMINED,
                ) from None
            raise delivery_class.mark(
                ActionableError(
                    "強制停止により追送の処理を取り消しました",
                    next_action="停止の結果を確認してから必要な指示を追送する",
                ),
                delivery_class.RESENDABLE,
            ) from None
        except ActionableError as error:
            if delivery_id and wake and delivery_class.classify(error) in (delivery_class.RESENDABLE, delivery_class.REJECTED):
                self._deliveries().not_delivered(session_id, delivery_id, wake)
            raise
        finally:
            _REPLY_AT_TIMEOUT.reset(reply_token)
            sends.discard(task)
            if not sends:
                self._active_sends.pop(session_id, None)
                self._resume_locks.pop(session_id, None)

    async def _send_message_response(
        self,
        session_id: str,
        prompt: str | None,
        instruction: str | None,
        extra_params: Mapping[str, str] | None,
        contract_changes: Mapping[str, str] | None,
        supplement: str | None,
        new_assignment: bool,
        delivery_id: str | None = None,
        attempt: str | None = None,
    ) -> manager_types.Delivered | manager_types.HandoffRequired:
        wake = delivery_class.wake_attempt(delivery_id) if delivery_id else None
        with (
            self._deliveries().before_wake(session_id, delivery_id, wake) if delivery_id and wake else contextlib.nullcontext()
        ):
            await self._drain_diagnostics()
            pending = self._pending_resumes.get(session_id)
            current = (
                pending.state
                if pending is not None
                else (self.sessions.get(session_id) or self.expired_sessions.get(session_id))
            )
            if current is None:
                current = await self._resolve_stopped_session(session_id)
            if current is None:
                await self.take_over_orphaned_session(session_id)
                await self._raise_if_owner_lost(session_id)
                current = await self._restore_registry_session(session_id)
            registry_resolved = self._is_registry_resume_state(current)
            prompt = await run_file_operation(
                launch_requests.continuation_prompt,
                current.prompt if current is not None else "",
                current.followup_prompts if current is not None else (),
                prompt=prompt,
                instruction=instruction,
                extra_params=extra_params,
                supplement=supplement,
                cwd=current.cwd if current is not None else "",
            )
            if (
                delivery_id is not None
                and not wake
                and (known := self._deliveries().known(session_id, delivery_id)) is not None
                and known != "not_delivered"
            ):
                # 既知の配送IDには続行や後任の判定より先に答える（受理済みの指示を後任へ重ねない）。  # pyfltr: allow-comment
                return self._known_delivery(known, current, session_id, delivery_id)
            if current is not None and pending is None:
                handoff = (
                    await self._continuation_handoff_reason(current, new_assignment=new_assignment)
                    if self._hands_off()
                    else None
                )
                if handoff is not None:
                    validate_prompt(prompt)
                    if delivery_id and wake:
                        self._deliveries().not_delivered(session_id, delivery_id, wake)
                    return {
                        "delivery": "reply_handoff_required",
                        "label": current.label,
                        "handoff_from": session_id,
                        "handoff_record_only": True,
                        "handoff_reason": handoff,
                    }
            if current is not None and pathlib.PurePath(current.cwd).is_absolute():
                require_working_directory(current.cwd, session_id if self._hands_off() else None)
            delivery_prompt = subagent_contract.mark_contract_update(prompt) if contract_changes else prompt
            if delivery_id is not None:
                validate_prompt(delivery_prompt)
            if delivery_id is not None and not wake:
                known = self._deliveries().reserve(session_id, delivery_id, attempt=attempt)
                if known is not None:
                    return self._known_delivery(known, current, session_id, delivery_id)
        resuming = current if pending is None and (not isinstance(current, SessionState) or current.turn_completed) else None
        abandoned_token = responses.ABANDONED_RESUME.set(None)
        issued_token = delivery_records.ISSUED.set(issued := [False])
        try:
            response = await self._deliver_message(session_id, delivery_prompt, delivery_id=delivery_id, resuming=resuming)
        except asyncio.CancelledError:
            session = self.sessions.get(session_id)
            if delivery_id is not None and attempt is not None:
                if session is not None and session.engine == "codex" and session.turn_start_ambiguous:
                    self._deliveries().settle(
                        session_id,
                        delivery_id,
                        "reply_ambiguous",
                        attempt=attempt,
                        stage="after_send",
                        reason="turn/startを送出した後に応答を失い、受理を照合できなかった",
                    )
                elif (abandoned := responses.ABANDONED_RESUME.get()) is not None:
                    self._settle_when_resume_ends(session_id, delivery_id, attempt, *abandoned)
                else:
                    self._deliveries().settle_interrupted(session_id, delivery_id, attempt, issued=issued[0])
            raise
        except Exception as error:
            if delivery_id is not None and attempt is not None:
                if delivery_class.classify(error) == delivery_class.RESENDABLE:
                    # 拒否した側が未配送と確定した。渡す処理に入った後でも、受理されていない。  pyfltr: allow-comment
                    self._deliveries().not_delivered(session_id, delivery_id, attempt)
                elif not issued[0]:
                    self._deliveries().settle_interrupted(session_id, delivery_id, attempt, issued=False)
            raise
        finally:
            delivery_records.ISSUED.reset(issued_token)
            responses.ABANDONED_RESUME.reset(abandoned_token)
        if delivery_id is not None:
            self._deliveries().record_delivery_response(
                session_id,
                delivery_id,
                attempt,
                response,
                codex=current is not None and current.engine == "codex",
            )
        snapshot: manager_types.Delivered = {"delivery": response["delivery"], "label": response["label"]}
        if "error" in response:
            snapshot["error"] = response["error"]
        if "delivery_evidence" in response:
            snapshot["delivery_evidence"] = response["delivery_evidence"]
        _REPLY_AT_TIMEOUT.set(snapshot)
        if contract_changes:
            launch_prompt = current.prompt if current is not None and current.launch_kind != "shell" else ""
            await subagent_contract.record_followup(response, session_id, contract_changes, launch_prompt)
        session = self.sessions.get(session_id)
        if session is not None and response["delivery"] != "reply_failed":
            session.followup_prompts += (prompt,)
            session.touch()
            await session.drain_registration()
        if self._status_writer is not None:
            if session is not None:
                # 開始時と同じbest-effort公開で、配送結果と同じsessionの待機登録を保つ。  pyfltr: allow-comment
                await self._save_started_session(session)
            response["root_session_id"] = self._status_writer.root_session_id
        notices = await self._read_registry_notices(session_id) if registry_resolved else []
        previous = response.pop("previous_result", None)
        if isinstance(previous, state.PreviousResult) and previous.end is not None:
            try:
                previous = await self._claim_resume_result(previous.origin, previous, collector="send-message")
            except retained_results.ResultBeingCollected:
                # 配送は既に完了した。先行CLIを待たず、原本を次のwaitに残す。  pyfltr: allow-comment
                previous = None
        if previous:
            response["previous_result"] = dict(previous)
        self._deliver_notices(cast(dict[str, Any], response), notices)
        return response

    def _settle_when_resume_ends(
        self, session_id: str, delivery_id: str, attempt: str, pending: PendingResume, ticket: int
    ) -> None:
        """呼び出し元が去った追送の配送管理表を、残った再開で要求の扱いが決まった時に確定する。  pyfltr: allow-comment"""

        def settle(outcome: TicketOutcome) -> None:
            session = self.sessions.get(session_id)
            if outcome == "delivered":
                delivery, stage, reason = "reply_started", "accepted", "turn/startの受理を確認した"
            elif outcome == "withdrawn":
                delivery, stage = "not_delivered", "before_send"
                reason = "呼び出し元が去った時点で、この指示のturn/startを始めていない"
            elif session is not None and session.engine == "codex" and not session.codex_start_requested:
                delivery, stage, reason = "not_delivered", "before_send", "この指示のturn/startを送出する前に再開が止まった"
            else:
                delivery, stage, reason = (
                    "reply_ambiguous",
                    "after_send",
                    "turn/startの送出を否定できず、受理も確認できなかった",
                )
            try:
                self._deliveries().settle(session_id, delivery_id, delivery, attempt=attempt, stage=stage, reason=reason)
            except (OSError, TimeoutError, ValueError) as error:
                _LOG.warning(
                    "呼び出し元が去った追送の配送管理表を確定できませんでした: session_id=%s error=%s。"
                    "管理表は予約のまま残り、同じ配送IDの再送は結果不明として止まる",
                    session_id,
                    error,
                )

        pending.prompt.watch(ticket, settle)

    def _known_delivery(
        self, known: str, current: SessionState | SessionResumeState | None, session_id: str, delivery_id: str
    ) -> manager_types.Delivered:
        # 確定済みは配送しない。予約のままか結果不明のIDも、成否を照合できないので配送しない。  # pyfltr: allow-comment
        label = current.label if current is not None else None
        receipt = self._deliveries().receipt(session_id, delivery_id)
        mark = receipt["mark"] if receipt is not None else known
        if (wake := delivery_class.wake_attempt(delivery_id)) and (not receipt or receipt.get("attempt") != wake):
            mark = "unconfirmed"
        delivery = "reply_duplicate" if mark == "accepted" else "reply_failed" if mark == "not_delivered" else "reply_ambiguous"
        response: manager_types.Delivered = {"delivery": delivery, "label": label}
        if receipt is not None and "stage" in receipt:
            response["delivery_evidence"] = receipt
        return response

    def _hands_off(self) -> bool:
        """`handoff_from`での交代を受け付けるか。受け付けない担当には、交代を求めず、案内もしない。  pyfltr: allow-comment"""
        return True

    async def _continuation_handoff_reason(
        self, current: SessionState | SessionResumeState, *, new_assignment: bool
    ) -> manager_types.HandoffReason | None:
        if current.status != "completed" or (
            isinstance(current, SessionState) and (not current.result_available or current.live_child_session_ids)
        ):
            return None
        if result_projection.is_finalized_wait_statement({"status": current.status, "error": current.error}):
            return None
        if not launch_requests.role_model_was_explicit(current) and await self._preferred_candidate_recovered(current):
            return "preferred_recovered"
        if new_assignment:
            if session_handoff.cache_window_elapsed(current, datetime.datetime.now(datetime.UTC)):
                return "cache_elapsed_or_unknown"
            return "new_assignment"
        return None

    async def _preferred_candidate_recovered(self, current: SessionState | SessionResumeState) -> bool:
        preference = current.launch_preference or {}
        expected = preference.get("preferred")
        reason = preference.get("reason")
        if (
            not current.model_type
            or not isinstance(expected, dict)
            or reason not in ("preferred", "unavailable", "unknown", "usage_limit")
        ):
            return False
        previous_head = (expected.get("engine"), expected.get("model"), expected.get("effort"))
        quota = current.preferred_codex_quota if reason == "usage_limit" and previous_head[0] == "codex" else None
        # 起動側の先頭と現在の役割の先頭が違う場合も、応答の実観測を要する。 pyfltr: allow-comment
        codex_fallback = current.model_type == "orchestrate" and current.launch_kind == "delegate" and current.engine == "codex"
        match_previous_head = reason != "preferred"
        observations = (
            []
            if reason == "usage_limit"
            else [
                candidate
                for candidate in self.sessions.values()
                if candidate.session_id != current.session_id
                and candidate.cwd == current.cwd
                and candidate.launch_kind == current.launch_kind
                and (
                    (codex_fallback and candidate.engine != "codex")
                    or ((candidate.engine, candidate.model, candidate.effort) == previous_head) == match_previous_head
                )
                and candidate.model_output_observed
                and candidate.error is None
                and candidate.api_error is None
                and display_time.iso_sort_key(candidate.last_model_response_at) > display_time.iso_sort_key(current.started_at)
            ]
        )
        if not observations and quota is None:
            return False
        role = await run_file_operation(launch_requests.current_role_model, current) or current.model_type
        observed = {
            (candidate.engine, candidate.model, candidate.effort) for candidate in observations if candidate.model_type == role
        }
        if not observed and quota is None:
            return False
        with contextlib.suppress(ActionableError):
            candidates, excluded, preferred = await self._resolve_start_candidates(
                role,
                launch_kind=current.launch_kind,
            )
            if (
                codex_fallback
                and role == "orchestrate"
                and any(item[0] != "codex" and item in observed and item not in excluded for item in candidates)
            ):
                return True
            if preferred in excluded:
                return False
            if preferred in observed:
                return True
            if quota is not None and preferred == previous_head:
                recover = cast(
                    Callable[[dict[str, Any], str, state.LaunchKind, str], Awaitable[bool]] | None,
                    getattr(self._backend("codex"), "recovered_quota", None),
                )
                return recover is not None and await recover(quota, current.cwd, current.launch_kind, role)
        return False

    async def _deliver_message(
        self,
        session_id: str,
        prompt: str,
        *,
        delivery_id: str | None = None,
        resuming: SessionState | SessionResumeState | None = None,
    ) -> manager_types.Delivered:
        """終えたレーン担当の再開は、同じレーンで別の担当が動いていない時だけ配送する。  pyfltr: allow-comment"""
        if resuming is None:
            return await self._deliver_reply(session_id, prompt, delivery_id=delivery_id)
        try:
            async with self._lane_worker(
                resuming.prompt, resuming.cwd, resuming.launch_kind, replaces=session_id, resumed=True
            ):
                response = await self._deliver_reply(session_id, prompt, delivery_id=delivery_id)
                if (session := self.sessions.get(session_id)) is not None:
                    await session.drain_registration()
                return response
        except lane_workers.LaneWorkerConflict as error:
            raise delivery_class.mark(error, delivery_class.RESENDABLE) from None

    async def _deliver_reply(self, session_id: str, prompt: str, *, delivery_id: str | None = None) -> manager_types.Delivered:
        validate_prompt(prompt)
        await self._wait_for_resource_release(session_id)
        if self._status_writer is not None:
            await self._status_writer.drain()
        await self.take_over_orphaned_session(session_id)
        prompt = wrap_delivery_body(prompt)
        resume_lock = self._resume_locks.setdefault(session_id, asyncio.Lock())
        while True:
            async with resume_lock:
                pending = self._pending_resumes.get(session_id)
                if pending is not None:
                    ticket, changed = pending.prompt.submit_or_observe(prompt)
                    if ticket is not None:
                        delivery_records.mark_issued()
                        return cast(manager_types.Delivered, await self._resume_response(pending, ticket))
                    if changed is not None:
                        await changed.wait()
                    else:
                        await asyncio.shield(pending.task)
                    continue
                retained = self.sessions.get(session_id)
                if (
                    retained is not None
                    and retained.retention_deadline is not None
                    and asyncio.get_running_loop().time() >= retained.retention_deadline
                ):
                    self._expire_session(session_id)
                stopped_state = await self._resolve_stopped_session(session_id)
                if stopped_state is None:
                    stopped_state = await self._restore_registry_session(session_id)
                resume_state = stopped_state or self.expired_sessions.get(session_id)
                if resume_state is not None:
                    previous_result = cast(manager_types.StoppedResult | None, self._stopped_result_response(resume_state))
                    delivery_records.mark_issued()
                    return await self._resume_and_reply(
                        resume_state,
                        prompt,
                        previous_result,
                    )
                session = await self._get_session(session_id)
            async with session.turn_control_lock:
                if session.interrupt_requested and not session.terminal:
                    raise result_projection.resend_after_wait(f"session is being interrupted: {session_id}")
            if self._status_writer is not None and session.result_available and not session.result_delivered:
                # 配送の打ち切りで追送の応答がなくても、直前の結果はCLIに残す。  pyfltr: allow-comment
                await self._status_writer.retain_result_async(session)
            try:
                await launch_requests.reject_stale_role_reply(session)
                delivery_records.mark_issued()
                with NEW_INSTRUCTION.set((session.session_id, session.turn_seq + 1)):
                    result = await self._send_with_resources(session, prompt, delivery_id=delivery_id)
            except SessionOwnerGoneError:
                async with resume_lock:
                    if self.sessions.get(session_id) is not session:
                        continue
                    self._expire_session(session_id)
                    resume_state = self.expired_sessions[session_id]
                    previous_result = cast(manager_types.StoppedResult | None, self._stopped_result_response(resume_state))
                    return await self._resume_and_reply(
                        resume_state,
                        prompt,
                        previous_result,
                    )
            delivery = result["delivery"]
            # 受理は呼出元で登録の完了を待つ前に保存する。  # pyfltr: allow-comment
            if delivery in {"reply_started", "reply_ambiguous"}:
                session.reset_progress()
            response: manager_types.Delivered = {"delivery": delivery, "label": session.label}
            error = result.get("error")
            if delivery == "reply_failed" and isinstance(error, dict) and error.get("requestNotSent") is True:
                response["error"] = {key: error[key] for key in ("requestNotSent", "beforeSendReason") if key in error}
            if (
                delivery == "reply_failed"
                and isinstance(error, dict)
                and error.get("codexErrorInfo") == codex_resume_state.WRITER_CONFLICT
            ):
                response["error"] = {"codexErrorInfo": codex_resume_state.WRITER_CONFLICT}
            if result["delivery"] != "steered" and delivery in REPLY_DELIVERIES:
                response["previous_result"] = result["previous_result"]
            return response
