from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import pathlib
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

from agent_toolkit._agents_server import (
    admission,
    codex_resume_state,
    delivery_uncertainty,
    launch_requests,
    manager_start,
    manager_types,
    responses,
    result_projection,
    session_handoff,
    state,
    subagent_contract,
)
from agent_toolkit._agents_server.delivery_uncertainty import DEFAULT_SEND_MESSAGE_TIMEOUT
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.input_validation import validate_prompt
from agent_toolkit._agents_server.launch_requests import wrap_delivery_body
from agent_toolkit._agents_server.launch_requests_preflight import require_working_directory
from agent_toolkit._agents_server.session_errors import (
    ActionableTimeoutError,
    AdmissionWaitCancelled,
    SessionOwnerGoneError,
)
from agent_toolkit._agents_server.state import (
    SessionResumeState,
    SessionState,
)
from agent_toolkit._agents_server.state_resume import NEW_INSTRUCTION
from agent_toolkit._atk import lane_workers
from agent_toolkit._common import (
    delivery_class,
    display_time,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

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
        excludes_admission_wait: bool = False,
    ) -> dict[str, Any]:
        """`excludes_admission_wait`は、起動枠を待つ時間を`timeout`に数えない。  pyfltr: allow-comment"""
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise delivery_class.mark(
                ActionableError(
                    Check.MISTAKE.explain("timeout must be positive"),
                    next_action="`timeout`を省略して270秒で待つか、正の秒数を指定する",
                ),
                delivery_class.REJECTED,
            )
        if session_id in self._force_stopping:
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
        deadline_token = admission.DEADLINE.set(None)
        try:
            async with asyncio.timeout(float(timeout)) as deadline:
                if excludes_admission_wait:
                    admission.DEADLINE.set(deadline)
                return dict(
                    await self._send_message_response(
                        session_id,
                        prompt,
                        instruction,
                        extra_params,
                        contract_changes,
                        supplement,
                        new_assignment,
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
                raise delivery_class.mark(
                    ActionableTimeoutError(
                        f"send_message timed out: {session_id}; message was not delivered (waiting for a slot)",
                        next_action="同じ内容で`send_message`を再送できる。起動枠の待ちが続く場合は`timeout`を延ばす",
                    ),
                    delivery_class.RESENDABLE,
                ) from exc
            raise delivery_class.mark(
                ActionableTimeoutError(
                    f"send_message timed out: {session_id}; delivery is undetermined",
                    next_action=delivery_uncertainty.send_message_uncertain_action(None, session_id),
                ),
                delivery_class.UNDETERMINED,
            ) from exc
        except admission.CallerGone as exc:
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
        finally:
            _REPLY_AT_TIMEOUT.reset(reply_token)
            admission.DEADLINE.reset(deadline_token)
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
    ) -> manager_types.Delivered | manager_types.HandoffRequired:
        pending = self._pending_resumes.get(session_id)
        current = (
            pending.state
            if pending is not None
            else (self._resolve_expired_session(session_id) or await self._get_session(session_id))
        )
        prompt = await run_file_operation(
            launch_requests.continuation_prompt,
            current.prompt,
            prompt=prompt,
            instruction=instruction,
            extra_params=extra_params,
            supplement=supplement,
            cwd=current.cwd,
        )
        if pending is None and (handoff := await self._continuation_handoff_reason(current, new_assignment=new_assignment)):
            validate_prompt(prompt)
            return {
                "delivery": "reply_handoff_required",
                "label": current.label,
                "handoff_from": session_id,
                "handoff_record_only": True,
                "handoff_reason": handoff,
            }
        if pathlib.PurePath(current.cwd).is_absolute():
            require_working_directory(current.cwd, session_id)
        delivery_prompt = subagent_contract.mark_contract_update(prompt) if contract_changes else prompt
        resuming = current if pending is None and (not isinstance(current, SessionState) or current.turn_completed) else None
        response = await self._deliver_message(session_id, delivery_prompt, resuming=resuming)
        snapshot: manager_types.Delivered = {"delivery": response["delivery"], "label": response["label"]}
        if "error" in response:
            snapshot["error"] = response["error"]
        _REPLY_AT_TIMEOUT.set(snapshot)
        if contract_changes:
            launch_prompt = current.prompt if current.launch_kind != "shell" else ""
            await subagent_contract.record_followup(response, contract_changes, launch_prompt)
        session = self.sessions.get(session_id)
        if session is not None and response["delivery"] != "reply_failed":
            session.followup_prompts += (prompt,)
            session.touch()
        return response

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
                for candidate in await self._peers()
                if candidate.session_id != current.session_id
                and candidate.cwd == current.cwd
                and candidate.launch_kind == current.launch_kind
                and (
                    (codex_fallback and candidate.engine != "codex")
                    or ((candidate.engine, candidate.model, candidate.effort) == previous_head) == match_previous_head
                )
                and candidate.responded_at is not None
                and display_time.iso_sort_key(candidate.responded_at) > display_time.iso_sort_key(current.started_at)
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
        resuming: SessionState | SessionResumeState | None = None,
    ) -> manager_types.Delivered:
        """終えたレーン担当の再開は、同じレーンで別の担当が動いていない時だけ配送する。  pyfltr: allow-comment"""
        if resuming is None:
            return await self._deliver_reply(session_id, prompt)
        try:
            async with self._lane_worker(
                resuming.prompt, resuming.cwd, resuming.launch_kind, replaces=session_id, resumed=True
            ):
                return await self._deliver_reply(session_id, prompt)
        except lane_workers.LaneWorkerConflict as error:
            raise delivery_class.mark(error, delivery_class.RESENDABLE) from None

    async def _deliver_reply(self, session_id: str, prompt: str) -> manager_types.Delivered:
        validate_prompt(prompt)
        await self._wait_for_resource_release(session_id)
        prompt = wrap_delivery_body(prompt)
        resume_lock = self._resume_locks.setdefault(session_id, asyncio.Lock())
        while True:
            async with resume_lock:
                pending = self._pending_resumes.get(session_id)
                if pending is not None:
                    ticket, changed = pending.prompt.submit_or_observe(prompt)
                    if ticket is not None:
                        return cast(manager_types.Delivered, await self._resume_response(pending, ticket))
                    if changed is not None:
                        await changed.wait()
                    else:
                        await asyncio.shield(pending.task)
                    continue
                if (resume_state := self._resolve_expired_session(session_id)) is not None:
                    previous_result = cast(manager_types.StoppedResult | None, self._stopped_result_response(resume_state))
                    return await self._resume_and_reply(
                        resume_state,
                        prompt,
                        previous_result,
                    )
                session = await self._get_session(session_id)
            async with session.turn_control_lock:
                if session.interrupt_requested and not session.terminal:
                    raise result_projection.resend_after_wait(f"session is being interrupted: {session_id}")
            try:
                await launch_requests.reject_stale_role_reply(session)
                with NEW_INSTRUCTION.set((session.session_id, session.turn_seq + 1)):
                    result = await self._send_with_resources(session, prompt)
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
            if result["delivery"] != "steered" and delivery in REPLY_DELIVERIES and (previous := result["previous_result"]):
                response["previous_result"] = previous
            return response
