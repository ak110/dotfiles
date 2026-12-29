from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import pathlib
import typing
import uuid
from collections.abc import AsyncGenerator
from typing import Any, cast

from agent_toolkit._agents_server import (
    child_environment,
    clone_trust,
    engine_availability,
    engine_types,
    gemini,
    launch_requests,
    repeated_output,
    result_contract,
    result_projection,
    resume_waits,
    session_errors,
    session_identity,
    shared_layout,
    shared_roots,
)
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.input_validation import validate_prompt
from agent_toolkit._agents_server.session_errors import SessionInitializationTimeoutError
from agent_toolkit._agents_server.state import (
    LaunchKind,
    ModelCandidate,
    ResumePrompt,
    SessionState,
    initialize_turn,
    local_now,
)
from agent_toolkit._atk import config_resolution
from agent_toolkit._common import delegated_session as _delegated_session
from agent_toolkit._common import (
    inherited_venv,
    mcp_environment,
    plugin_environment,
    private_directory,
    process_tree,
    runtime_environment,
    stream_lines,
)
from agent_toolkit._common.diagnostic_redaction import RETAINED_BYTES, DiagnosticTail, diagnostic_excerpt
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.cli-turn")
_STDERR_LIMIT_CHARS = 4000
_STOP_TIMEOUT = 5.0


def _child_env(root_session_id: str | None, prompt: str) -> dict[str, str]:
    env = dict(runtime_environment.environment())
    inherited_venv.strip_inherited_venv(env)
    inherited_venv.strip_distribution_pythonpath(env)
    mcp_environment.strip_conversation_context(env)
    env.pop(_delegated_session.SLOT_PRIORITY_ENV, None)
    # 親の会話環境を除いた後に設定し、端末上でもエージェントの実行と分かるようにする。
    # 親のホスト名は継がない。 pyfltr: allow-comment(判断の理由)
    env["AI_AGENT"] = "1"
    env.setdefault(*child_environment.CHECK_THREADS)
    env[_delegated_session.DELEGATED_SESSION_ENV] = "1"
    if _delegated_session.SLOT_PRIORITY_ENV in _delegated_session.launch_environment(prompt):
        env[_delegated_session.SLOT_PRIORITY_ENV] = "1"
    env.update(_delegated_session.provisional_exclusion_environment(prompt))
    if root_session_id is not None:
        env[_delegated_session.OWNER_SESSION_ENV] = root_session_id
    # ClaudeとCodexの委譲先と同じく、起動元の一時ディレクトリではなく保持した配布物の`atk`を使わせる。
    # pyfltr: allow-comment(判断の理由)
    env = plugin_environment.cli_environment(plugin_roots.SERVER_PLUGIN_ROOT, env)
    env[_delegated_session.PLUGIN_ROOT_ENV] = str(plugin_roots.SERVER_PLUGIN_ROOT)
    return env


class CliTurnManager:
    ENGINE: typing.ClassVar[str]
    NAME: typing.ClassVar[str]
    LOG: typing.ClassVar[logging.Logger]
    RECORD_INPUT: typing.ClassVar[bool] = False
    INTERACTIVE_STDIO: typing.ClassVar[bool] = False
    PROMPT_STDIN: typing.ClassVar[bool] = False

    @staticmethod
    def build_command(prompt: str, model: str | None, effort: str | None, conversation_id: str | None) -> list[str]:
        raise NotImplementedError

    async def prepare_command(
        self,
        prompt: str,
        model: str | None,
        effort: str | None,
        conversation_id: str | None,
        environment: dict[str, str],
    ) -> list[str]:
        del environment
        return self.build_command(prompt, model, effort, conversation_id)

    @staticmethod
    def system_prompt(launch_kind: LaunchKind) -> str:
        raise NotImplementedError

    @staticmethod
    def event_session_id(payload: dict[str, Any]) -> str | None:
        raise NotImplementedError

    async def process_event(self, session: SessionState, payload: dict[str, Any], *, stderr: str = "") -> bool:
        raise NotImplementedError

    async def events(
        self,
        process: asyncio.subprocess.Process,
        cwd: str,
        prompt: str,
        model: str | None,
        effort: str | None,
        conversation_id: str | None,
        launch_kind: LaunchKind,
    ) -> AsyncGenerator[dict[str, Any]]:
        del cwd, prompt, model, effort, conversation_id, launch_kind
        assert process.stdout is not None
        async for line in stream_lines.iter_lines(process.stdout):
            if (payload := decode_event(line)) is not None:
                yield payload

    def finish_process(self, session: SessionState, returncode: int | None, stderr: str, finalized: bool) -> None:
        del session, returncode
        if not finalized:
            raise session_errors.DelegateBackendError(f"{self.NAME} ended before the result event: stderr={stderr}")

    async def __aenter__(self) -> typing.Self:
        return self

    async def __aexit__(self, *_exception: object) -> None:
        await self.close()

    START_FAILURE_EXCLUDES_CANDIDATE: typing.ClassVar[bool] = True
    ACCEPTS_INPUT_WHILE_RUNNING: typing.ClassVar[bool] = False
    INTERRUPT_REQUIRES_TURN_ID: typing.ClassVar[bool] = False

    @staticmethod
    def unavailable_reason(session: SessionState) -> str | None:
        error = engine_availability.failure_error(session)
        if error is None or session.turn_seq > 1 or session.current_turn_output_observed:
            return None
        if text := error.get("stderr") or error.get("message"):
            return str(text)
        return f"{session.engine} CLI failed"

    def __init__(
        self,
        sessions: dict[str, SessionState] | None = None,
        condition: asyncio.Condition | None = None,
        log_directory: pathlib.Path | None = None,
        *,
        root_session_id: str | None = None,
        validate_session_id: session_identity.IdentityValidator | None = None,
    ) -> None:
        self.sessions = sessions if sessions is not None else {}
        self._condition = condition if condition is not None else asyncio.Condition()
        self._log_directory = log_directory
        self._root_session_id = root_session_id
        self._validate_session_id = validate_session_id or session_identity.identity_validator(self.sessions, root_session_id)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._task_sessions: dict[asyncio.Task[Any], str] = {}
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self._writer_session_ids: dict[str, str] = {}
        self._cancelled_turns: dict[str, int] = {}

    async def start(
        self,
        prompt: str,
        cwd: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        model_type: str | None = None,
        launch_kind: LaunchKind = "delegate",
        excluded_candidates: frozenset[ModelCandidate] = frozenset(),
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
    ) -> SessionState:
        return await self._start_turn(
            prompt,
            cwd,
            model,
            effort,
            session=None,
            conversation_id=None,
            model_type=model_type,
            launch_kind=launch_kind,
            excluded_candidates=excluded_candidates,
            turn_seq=1,
            request_prompt=request_prompt if request_prompt is not None else prompt,
            result_contract_recovery_consumed=result_contract_recovery_consumed,
        )

    async def resume(
        self,
        session_id: str,
        prompt: ResumePrompt | str,
        cwd: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        model_type: str | None = None,
        launch_kind: LaunchKind = "delegate",
        excluded_candidates: frozenset[ModelCandidate] = frozenset(),
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
        turn_seq: int = 0,
        fast_mode: bool | None = None,
    ) -> SessionState:
        del fast_mode
        await self._stop_owned_task(session_id)
        resume_text = await _resume_text(prompt)
        return await self._start_turn(
            resume_text,
            cwd,
            model,
            effort,
            session=None,
            conversation_id=session_id,
            model_type=model_type,
            launch_kind=launch_kind,
            excluded_candidates=excluded_candidates,
            turn_seq=turn_seq + 1,
            request_prompt=request_prompt,
            result_contract_recovery_consumed=result_contract_recovery_consumed,
        )

    async def send_message(self, session: SessionState, prompt: str) -> engine_types.CliReply:
        return await self._reply(session, prompt, repair_result_contract=False)

    async def recover_result_contract(self, session: SessionState, prompt: str) -> engine_types.CliReply:
        return await self._reply(session, prompt, repair_result_contract=True)

    async def _reply(self, session: SessionState, prompt: str, *, repair_result_contract: bool) -> engine_types.CliReply:
        validate_prompt(prompt)
        async with session.turn_control_lock:
            held = None
            resume_waits.claim_hold(session)
            if repair_result_contract:
                if not session.result_contract_recovery_pending or not session.result_contract_recovery_consumed:
                    raise RuntimeError("返却形式の回復を予約した保留結果がありません")
            else:
                held = resume_waits.HeldTurn.capture(session)
                if held is None and not session.terminal:
                    raise result_projection.resend_after_wait(f"the active {self.NAME} turn has not finished")
            live, ended = set(session.live_child_session_ids), set(session.terminal_child_session_ids)
            try:
                if held is not None:
                    resume_waits.finalize_pending_result(session, touch=False)
                    session.live_child_session_ids |= live
                    session.terminal_child_session_ids |= ended
                if not repair_result_contract:
                    await launch_requests.reject_stale_role_reply(session)
                previous_result = session.previous_result()
                await self._stop_owned_task(session.session_id)
                await self._start_turn(
                    prompt,
                    session.cwd,
                    session.model,
                    session.effort,
                    session=session,
                    conversation_id=session.session_id,
                    model_type=session.model_type,
                    launch_kind=session.launch_kind,
                    excluded_candidates=session.excluded_candidates,
                    turn_seq=session.turn_seq + 1,
                )
            except BaseException:
                if held is not None and session.turn_seq == held.turn_seq:
                    held.restore(session)
                raise
        return {"delivery": "reply_started", "previous_result": previous_result}

    def use_api_key(self, process: asyncio.subprocess.Process) -> None:
        del process

    def interrupted_error(self, session: SessionState) -> dict[str, Any] | None:
        del session

    async def interrupt(self, session: SessionState) -> None:
        # `_kill_with_interrupt` は同じロックの中で中断を予約してから呼ぶ。 pyfltr: allow-comment(連動先)
        if session.interrupt_requested and session.turn_control_lock.locked():
            await self._interrupt_locked(session)
            return
        async with session.turn_control_lock:
            await self._interrupt_locked(session)

    async def _interrupt_locked(self, session: SessionState) -> None:
        if session.terminal:
            return
        session.interrupt_requested = True
        session.touch()
        await self._stop_owned_task(session.session_id)
        if not session.terminal:
            error = self.interrupted_error(session)
            finalize_turn(session, {"status": "interrupted", "agent_message": session.agent_message, "error": error})
        session.interrupt_requested = False
        await self._notify_waiters()

    async def release_session(self, session: SessionState) -> None:
        await self._stop_owned_task(session.session_id)
        self._writer_session_ids.pop(session.session_id, None)
        self._cancelled_turns.pop(session.session_id, None)

    async def close(self) -> None:
        await finish_task(asyncio.create_task(self._stop_tasks(tuple(self._tasks))))

    async def _stop_owned_task(self, session_id: str) -> None:
        await self._stop_tasks(tuple(task for task, owner in self._task_sessions.items() if owner == session_id))

    async def _stop_tasks(self, tasks: tuple[asyncio.Task[Any], ...]) -> None:
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        errors: list[Exception] = [
            error for task in tasks if not task.cancelled() and isinstance(error := task.exception(), Exception)
        ]
        for task in tasks:
            self._tasks.discard(task)
            self._task_sessions.pop(task, None)
        if errors:
            for error in errors[1:]:
                errors[0].add_note(f"停止時の別の失敗: {error!r}")
            raise errors[0]

    def _forget_task(self, task: asyncio.Task[Any]) -> None:
        if not task.cancelled() and task.exception() is not None:
            return
        self._tasks.discard(task)
        self._task_sessions.pop(task, None)

    async def _notify_waiters(self) -> None:
        async with self._condition:
            self._condition.notify_all()

    async def _start_turn(
        self,
        prompt: str,
        cwd: str,
        model: str | None,
        effort: str | None,
        *,
        session: SessionState | None,
        conversation_id: str | None,
        model_type: str | None,
        launch_kind: LaunchKind,
        excluded_candidates: frozenset[ModelCandidate],
        turn_seq: int,
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
    ) -> SessionState:
        loop = asyncio.get_running_loop()
        initialized: asyncio.Future[SessionState] = loop.create_future()
        task: asyncio.Task[Any] = asyncio.create_task(
            self._run(
                prompt,
                cwd,
                model,
                effort,
                initialized,
                session=session,
                conversation_id=conversation_id,
                model_type=model_type,
                launch_kind=launch_kind,
                excluded_candidates=excluded_candidates,
                turn_seq=turn_seq,
                request_prompt=request_prompt,
                result_contract_recovery_consumed=result_contract_recovery_consumed,
            )
        )
        self._tasks.add(task)
        if conversation_id is not None:
            self._task_sessions[task] = conversation_id

        def finished(done: asyncio.Task[Any]) -> None:
            self._forget_task(done)
            if not initialized.done():
                initialized.cancel()

        task.add_done_callback(finished)
        try:
            initialized_session = await asyncio.wait_for(initialized, timeout=shared_state.SESSION_INITIALIZATION_TIMEOUT)
            return initialized_session
        except TimeoutError as exc:
            await self._release_unstarted_task(task)
            if shared_state.finish_unowned_start(initialized, turn_seq, exc):
                await self._notify_waiters()
            raise SessionInitializationTimeoutError(
                f"{self.NAME} did not reach init within {shared_state.SESSION_INITIALIZATION_TIMEOUT:.0f}s: "
                f"cwd={cwd}, launch_kind={launch_kind}, model={model}"
            ) from exc
        except BaseException as exc:
            await self._release_unstarted_task(task)
            if (session is None or not session.interrupt_requested) and shared_state.finish_unowned_start(
                initialized, turn_seq, exc
            ):
                await self._notify_waiters()
            raise

    @staticmethod
    def _not_created(message: str) -> session_errors.DelegateBackendError:
        error = session_errors.DelegateBackendError(message)
        session_errors.mark_start_not_created(error, "backend_initialization")
        return error

    async def _release_unstarted_task(self, task: asyncio.Task[Any]) -> None:
        if not task.done() and not task.cancelling():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self._forget_task(task)

    async def _run(
        self,
        prompt: str,
        cwd: str,
        model: str | None,
        effort: str | None,
        initialized: asyncio.Future[SessionState],
        *,
        session: SessionState | None,
        conversation_id: str | None,
        model_type: str | None,
        launch_kind: LaunchKind,
        excluded_candidates: frozenset[ModelCandidate],
        turn_seq: int,
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
    ) -> None:
        process: asyncio.subprocess.Process | None = None
        continued = session
        stderr_text = ""
        stderr_task = None
        finalized = False
        input_recorded = False
        root_session_id = self._root_session_id
        connection: gemini.Connection | None = None
        try:
            async with contextlib.AsyncExitStack() as resources:
                digest = None
                if self.PROMPT_STDIN:
                    system = await run_file_operation(self.system_prompt, launch_kind)
                    digest = hashlib.sha256(system.encode()).digest()
                    if session is None or session.cli_prompt_digest != digest:
                        prompt = f"{system}\n\n{prompt}"
                environment = _child_env(root_session_id, session.prompt if session is not None else prompt)
                environment.update(await run_file_operation(clone_trust.environment, cwd))
                writer_session_id = None
                if root_session_id is not None:
                    writer_session_id = await self._writer_session_id(root_session_id, conversation_id)
                    environment["AGENT_TOOLKIT_STATUS_HOST_SESSION"] = writer_session_id
                    if session is not None:
                        await run_file_operation(
                            shared_roots.write_host_alias, root_session_id, writer_session_id, session.session_id
                        )
                command = await self.prepare_command(prompt, model, effort, conversation_id, environment)
                if self.ENGINE == "agy":
                    connection = await run_file_operation(
                        gemini.acquire,
                        resources,
                        model,
                        effort,
                        conversation_id,
                        session.gemini_connection if session else None,
                        turn_seq,
                    )
                    if session is not None:
                        session.gemini_connection = connection.kind if connection else None
                if connection:
                    environment["GEMINI_API_KEY"] = connection.key
                try:
                    process = await asyncio.create_subprocess_exec(
                        *command,
                        cwd=cwd,
                        env=environment,
                        stdin=asyncio.subprocess.PIPE if self.INTERACTIVE_STDIO or self.PROMPT_STDIN else None,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                except OSError as exc:
                    raise self._not_created(f"failed to start {self.NAME} ({command[0]}): {exc}") from exc
                stderr_task = asyncio.create_task(_read_stderr(process, connection.key if connection else None))
                resources.push_async_callback(_stop_reader, stderr_task)
                resources.push_async_callback(_terminate, process)
                if self.PROMPT_STDIN:
                    _send_prompt(process, prompt)
                if connection:
                    self.use_api_key(process)
                assert process.stdout is not None
                if session is not None and not self.INTERACTIVE_STDIO:
                    await self._attach_session(session, process, turn_seq)
                    if not initialized.done():
                        initialized.set_result(session)
                events = self.events(process, cwd, prompt, model, effort, conversation_id, launch_kind)
                resources.push_async_callback(events.aclose)
                acp_result = None
                async for payload in events:
                    if connection and (identifier := self.event_session_id(payload)):
                        await run_file_operation(connection.bind, identifier)
                    if self.INTERACTIVE_STDIO and session is not None and not initialized.done():
                        if self.event_session_id(payload) != session.session_id:
                            raise session_errors.DelegateBackendError(f"{self.NAME} returned an unexpected session_id")
                        await self._attach_session(session, process, turn_seq)
                        initialized.set_result(session)
                    if self.event_session_id(payload) is not None and session is None:
                        session = await self._create_session(
                            payload,
                            cwd=cwd,
                            model=model,
                            effort=effort,
                            model_type=model_type,
                            launch_kind=launch_kind,
                            excluded_candidates=excluded_candidates,
                            turn_seq=turn_seq,
                            conversation_id=conversation_id,
                        )
                        if connection:
                            session.gemini_connection = connection.kind
                        if root_session_id is not None and writer_session_id is not None:
                            await run_file_operation(
                                shared_roots.write_host_alias, root_session_id, writer_session_id, session.session_id
                            )
                            self._writer_session_ids[session.session_id] = writer_session_id
                        session.prompt = request_prompt or ""
                        session.result_contract_recovery_consumed = result_contract_recovery_consumed
                        await self._attach_session(session, process, turn_seq)
                        session.status = "starting"
                        session.touch()
                        if not initialized.done():
                            initialized.set_result(session)
                    if session is not None:
                        if self.RECORD_INPUT and not input_recorded:
                            session.cli_prompt_digest = digest
                            await run_file_operation(
                                self._append_event,
                                session.session_id,
                                {
                                    "type": "agent_toolkit_input",
                                    "engine": self.ENGINE,
                                    "timestamp": local_now(),
                                    "session_id": session.session_id,
                                    "prompt": prompt,
                                    "cwd": cwd,
                                    "model": model,
                                    "effort": effort,
                                },
                            )
                            input_recorded = True
                        if self.PROMPT_STDIN:
                            await self.process_event(session, payload)
                        event = {"timestamp": local_now(), **payload} if self.INTERACTIVE_STDIO else payload
                        await run_file_operation(self._append_event, session.session_id, event)
                        if self.INTERACTIVE_STDIO:
                            if isinstance(payload.get("result"), dict):
                                acp_result = payload
                            else:
                                await self.process_event(session, payload)
                try:
                    await process.wait()
                    if not stderr_task.done() and not (await asyncio.wait([stderr_task], timeout=1))[0]:
                        await process_tree.close_pipes(process)
                    stderr_text = await stderr_task
                except asyncio.CancelledError:
                    # 結果を受け取った後の中断が止めるのは終了待ちだけで、終えた作業を中断と報告すると再実行される。
                    # pyfltr: allow-comment(判断の理由)
                    if acp_result is not None and session is not None:
                        finalized = await self.process_event(session, acp_result)
                    raise
                if acp_result is not None and session is not None:
                    finalized = await self.process_event(session, acp_result, stderr=stderr_text)
                if session is None:
                    raise self._not_created(f"{self.NAME} ended before the init event: stderr={stderr_text}")
                self.finish_process(session, process.returncode, stderr_text, finalized)
                await self._notify_waiters()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001  # ターン境界。失敗を起動結果かセッションへ記録する
            if (
                stderr_task is not None
                and stderr_task.done()
                and not stderr_task.cancelled()
                and stderr_task.exception() is None
            ):
                stderr_text = stderr_task.result()
            if (
                session is not None
                and session.turn_seq == turn_seq
                and not finalized
                and (session.interrupt_requested or self._cancelled_turns.get(session.session_id) == turn_seq)
            ):
                finalize_turn(session, {"status": "interrupted", "agent_message": session.agent_message, "error": None})
                await self._notify_waiters()
            elif (
                session is not None
                and connection is not None
                and initialized.done()
                and not finalized
                and connection.kind == "credits"
                and gemini.payment_required(str(exc))
                and (conversation_id is not None or session.current_turn_output_observed)
            ):
                await self._continue_without_credits(prompt, session, excluded_candidates, turn_seq)
            elif not initialized.done() and (session is None or session is continued):
                if stderr_text and type(exc) is session_errors.DelegateBackendError and stderr_text not in str(exc):
                    exc.args = (f"{exc}: stderr={stderr_text}",)
                if self.ENGINE == "agy":
                    session_errors.mark_connection(exc, connection.kind if connection else "subscription")
                initialized.set_exception(exc)
            elif session is not None:
                if isinstance(exc, repeated_output.RepeatedOutputError):
                    repeated_output.end_turn(session)
                    await self._notify_waiters()
                elif not finalized:
                    _record_failure(session, exc, stderr_text)
                    await self._notify_waiters()
                if not initialized.done():
                    initialized.set_result(session)
        finally:
            if session is not None:
                if self._processes.get(session.session_id) is process:
                    self._processes.pop(session.session_id, None)
                if (
                    initialized.cancelled()
                    and not session.interrupt_requested
                    and shared_state.finish_unowned_start(initialized, turn_seq, asyncio.CancelledError(), session=session)
                ):
                    await self._notify_waiters()

    async def _continue_without_credits(
        self, prompt: str, session: SessionState, excluded_candidates: frozenset[ModelCandidate], turn_seq: int
    ) -> None:
        self.LOG.info("agy_credits_rejected session_id=%s retry=same_conversation", session.session_id)
        try:
            with config_resolution.payg_mode_scope("all"):
                await self._start_turn(
                    resume_waits.CONNECTION_FAILURE_NOTICE if session.current_turn_output_observed else prompt,
                    session.cwd,
                    session.model,
                    session.effort,
                    session=session,
                    conversation_id=session.session_id,
                    model_type=session.model_type,
                    launch_kind=session.launch_kind,
                    excluded_candidates=excluded_candidates,
                    turn_seq=turn_seq,
                )
        except Exception as error:  # noqa: BLE001  # ターン境界。続きを始められない失敗をセッションへ記録する
            if not session.terminal:
                _record_failure(session, error, "")
                await self._notify_waiters()

    async def _writer_session_id(self, root_session_id: str, conversation_id: str | None) -> str:
        if conversation_id is not None:
            if existing := self._writer_session_ids.get(conversation_id):
                return existing
            identity = shared_roots.StatusFileIdentity(root_session_id, f"{conversation_id}.json", conversation_id)
            owner = await run_file_operation(shared_roots.resolve_host_writer, identity, None)
            if owner.host_session_id is not None and owner != identity:
                return owner.host_session_id
        return uuid.uuid4().hex

    def _append_event(self, session_id: str, payload: dict[str, Any]) -> None:
        if self._log_directory is None:
            return
        if not shared_layout.valid_session_id(session_id):
            raise ValueError(Check.MISTAKE.explain(f"invalid {self.ENGINE} session_id: {session_id}"))
        try:
            self._log_directory.mkdir(mode=private_directory.MODE, parents=True, exist_ok=True)
            path = self._log_directory / f"{session_id}.jsonl"
            with contextlib.ExitStack() as descriptors:
                descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
                descriptors.callback(os.close, descriptor)
                stream = os.fdopen(descriptor, "a", encoding="utf-8")
                descriptors.pop_all()
                with stream:
                    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            self.LOG.warning("イベントログへの書き込みに失敗: %s", session_id, exc_info=True)

    async def _attach_session(self, session: SessionState, process: asyncio.subprocess.Process, turn_seq: int) -> None:
        self.sessions[session.session_id] = session
        self._processes[session.session_id] = process
        await session.attach_executor_async(process.pid)
        current_task = asyncio.current_task()
        if current_task is not None:
            self._task_sessions[current_task] = session.session_id
        same_turn = session.turn_seq == turn_seq
        session.turn_seq = turn_seq
        initialize_turn(session, preserve_waits=same_turn)

    async def _create_session(
        self,
        payload: dict[str, Any],
        *,
        cwd: str,
        model: str | None,
        effort: str | None,
        model_type: str | None,
        launch_kind: LaunchKind,
        excluded_candidates: frozenset[ModelCandidate],
        turn_seq: int,
        conversation_id: str | None,
    ) -> SessionState:
        session_id = self.event_session_id(payload)
        if not isinstance(session_id, str) or not session_id:
            raise session_errors.DelegateBackendError(f"{self.NAME} event did not contain session_id")
        if conversation_id is not None and session_id != conversation_id:
            raise session_errors.DelegateBackendError(f"{self.NAME} resume returned an unexpected session_id")
        await session_identity.validate_identity(self._validate_session_id, session_id, conversation_id)
        return SessionState(
            session_id=session_id,
            cwd=cwd,
            model_type=model_type,
            launch_kind=launch_kind,
            excluded_candidates=excluded_candidates,
            model=model,
            effort=effort,
            engine=self.ENGINE,
            turn_seq=turn_seq,
        )


async def _resume_text(prompt: ResumePrompt | str) -> str:
    if isinstance(prompt, str):
        return prompt
    captured: list[str] = []

    async def capture(text: str) -> None:
        captured.append(text)

    await prompt.deliver(capture)
    return captured[0]


def decode_event(line: bytes) -> dict[str, Any] | None:
    text = line.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        _LOG.debug("CLIの非JSON出力を無視: %s", diagnostic_excerpt(text, prefix_chars=200))
        return None
    return payload if isinstance(payload, dict) else None


def finalize_turn(session: SessionState, result: engine_types.TurnResult) -> None:
    if session.effort_resume_turn != session.turn_seq and result_contract.hold_invalid_result(
        session, cast(dict[str, Any], result), allow_hold=not session.interrupt_requested
    ):
        return
    session.interrupt_requested = False
    session.clear_hold()
    session.status = result["status"]
    session.agent_message = result["agent_message"]
    session.error = result["error"]
    session.record_turn_completed()
    session.touch()


def hold_for_children(session: SessionState) -> None:
    if session.status != "completed" or session.result_contract_recovery_pending or not resume_waits.holds_turn_result(session):
        return
    resume_waits.hold_turn_for_children(session)
    session.touch()


def _record_failure(session: SessionState, error: BaseException, stderr_text: str) -> None:
    failure: dict[str, Any] = {
        "message": str(error) or error.__class__.__name__,
        "engine": session.engine,
        "model": session.model,
        "stderr": diagnostic_excerpt(stderr_text.strip(), prefix_chars=_STDERR_LIMIT_CHARS),
    }
    _LOG.error(
        "cli_session_failure session_id=%s model=%s message=%s stderr=%s",
        session.session_id,
        session.model,
        diagnostic_excerpt(failure["message"], prefix_chars=_STDERR_LIMIT_CHARS),
        stderr_text,
    )
    finalize_turn(session, {"status": "failed", "agent_message": session.agent_message, "error": failure})


def _send_prompt(process: asyncio.subprocess.Process, prompt: str) -> None:
    """トランスポートは`close`の後も、残りの本文を書き終えてからパイプを閉じる。
    書き込みの完了を待つと、CLIが本文を読む前に出力でパイプを埋めた時に互いに止まるため、待たずに標準出力の読
    み取りへ進む。 pyfltr: allow-comment(外部制約)
    """
    assert process.stdin is not None
    process.stdin.write(prompt.encode("utf-8"))
    process.stdin.close()


async def _read_stderr(process: asyncio.subprocess.Process, key: str | None) -> str:
    if process.stderr is None:
        return ""
    tail = DiagnosticTail(_STDERR_LIMIT_CHARS)
    try:
        while chunk := await process.stderr.read(65536):
            tail.feed(chunk)
    except OSError as error:
        _LOG.warning("標準エラーを最後まで読めません: %s", error)
    excerpt = await asyncio.to_thread(tail.excerpt)
    if excerpt.source_bytes > RETAINED_BYTES:
        return "標準エラーが8MiBを超えたため秘匿に必要な文脈を保てません。CLIのログ出力を減らして再実行してください。"
    text = excerpt.text.strip()
    return text.replace(key, "[REDACTED]") if key else text


async def _stop_reader(task: asyncio.Task[str]) -> None:
    if not task.done() and not (await asyncio.wait([task], timeout=_STOP_TIMEOUT))[0]:
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _terminate(process: asyncio.subprocess.Process) -> None:
    async def release() -> None:
        await _terminate_process(process)
        if process.returncode is not None:
            await process_tree.close_pipes(process)

    await finish_task(asyncio.create_task(release()))


async def _terminate_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    result = await asyncio.to_thread(process_tree.stop_tree_by_pid, process.pid, timeout=_STOP_TIMEOUT)
    try:
        if process.returncode is None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), timeout=_STOP_TIMEOUT)
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), timeout=_STOP_TIMEOUT)
    finally:
        if result is not None:
            process_tree.log_residual(result.descriptions(exclude_pid=process.pid), context=f"CLI pid={process.pid}")
