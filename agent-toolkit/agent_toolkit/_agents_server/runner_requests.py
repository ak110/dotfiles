from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import pathlib
import sqlite3
import time
from collections.abc import Generator, Mapping
from typing import Any

from agent_toolkit._agents_server import (
    caller_credentials,
    conversation_inputs,
    effort_control,
    manager_start,
    opening_guard,
    operation_results,
    peer_sessions,
    result_projection,
    runner_answers,
    service_state,
    state,
    status_rows,
    subagent_contract,
    unread_sends,
)
from agent_toolkit._agents_server.runner_manager import RunnerManager
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._agents_server.state_resume import SessionResumeState, terminal_result_payload
from agent_toolkit._common import (
    agents_db,
    agents_replacement,
    delivery_class,
    file_lock,
    runtime_environment,
    startup_features,
)
from agent_toolkit._common.next_action import ActionableError

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")
SAVE_SECONDS = 2.0
_REGISTERED_FIELDS = (
    "startup_profile",
    "model_override_record",
    "task_role",
    "explicit_role_model",
    "claude_connection",
    "gemini_connection",
    "codex_model_provider",
    "turn_id",
    "model_output_observed",
)
_CODEC = service_state._StateCodec()
_WITHOUT_CREDENTIALS = (
    "この会話はClaudeの認証を環境変数か`--settings`で受け取って動くが、値（{names}）が担当のプロセスに届いていない。"
    "値はDBに残さないため、起動した側から受け取れない再開では使えない。別の課金先へ替えずに止めた"
)
_WITHOUT_CREDENTIALS_NEXT = (
    "同じ値を持つセッションから`atk agents send-message`で同じ依頼を送り直す。"
    "値を持つセッションがなければ、新しい担当を起動する"
)


class RequestHandler:
    def __init__(
        self, connection: sqlite3.Connection, agent: sqlite3.Row, run_id: str, withheld: Mapping[str, str] | None = None
    ) -> None:
        self.connection = connection
        self.agent = agent
        self.agent_id: str = agent["id"]
        self.run_id = run_id
        caller = json.loads(agent["caller"])
        given = dict(withheld or {})
        self.absent = sorted(caller_credentials.required(caller).difference(given))
        absent = sorted(set(caller.get("withheld", ())).difference(given))
        settings = given.pop(caller_credentials.SETTINGS, None) or caller.get("parent_settings")
        environment = {
            **caller["environment"],
            **given,
            agents_db.AGENT_ENV: self.agent_id,
            agents_db.RUN_ENV: run_id,
        }
        self.caller = runtime_environment.CallerContext(environment, pathlib.Path(caller["cwd"]), parent_settings=settings)
        self.manager = RunnerManager(agent, connection)
        self.manager.on_started = self._started
        self.manager.unread = self._unread_prompts
        self.manager.absent = tuple(absent)
        self.opening: int | None = None
        self.conv_id: str | None = agent["conv_id"]
        self.newest_message: int = dict(agent).get("newest_message") or 0
        self._saved_conversation = self.conv_id
        self.tasks: dict[int, asyncio.Task[None]] = {}
        self.switching: asyncio.Task[None] | None = None
        self.stopped = asyncio.Event()
        self.reopening = False
        self.closing = False
        self.engine_stopped = False
        self.yields = False
        self.unread: set[int] = set()
        self.steered: set[int] = set()
        self.reruns = False
        self.answers: dict[int, dict[str, Any]] = {}
        self.returned_turn: int | None = None
        self._dirty = True
        self._saved_at = 0.0

    @property
    def session(self) -> SessionState | None:
        return self.manager.sessions.get(self.conv_id) if self.conv_id is not None else None

    def row(self, session: SessionState) -> dict[str, Any]:
        return {
            **status_rows._serialize_session(session),
            **{name: getattr(session, name) for name in _REGISTERED_FIELDS},
            "weekly_limit_reset": peer_sessions.weekly_limit_reset(session),
            "session_id": self.agent_id,
        }

    def _started(self, session: SessionState) -> None:
        self.conv_id = session.session_id
        self.save(force=True)

    def save(self, *, force: bool = False) -> None:
        """会話のIDを初めて残す時は同期する。
        失うと、始まった会話を次のランナーが続けられない。 pyfltr: allow-comment(判断の理由)
        """
        session = self.session
        if session is None or not force and (not self._dirty or time.monotonic() - self._saved_at < SAVE_SECONDS):
            return
        executor = session.executor_process
        agents_db.update(
            self.connection,
            self.agent_id,
            synced=force or self.conv_id != self._saved_conversation,
            state="active",
            conv_id=self.conv_id,
            opening=self.opening,
            row=self.row(session),
            cwd=session.cwd,
            resume=_CODEC.encode(SessionResumeState.from_session(session)),
            engine_pid=None if executor is None else executor.pid,
            engine_start=None if executor is None else executor.create_time,
        )
        self._saved_conversation = self.conv_id
        self._dirty = False
        self._saved_at = time.monotonic()

    def _touched(self, _session_id: str) -> None:
        self._dirty = True
        self._track_children()

    def _track_children(self) -> None:
        """再開したターンは最初の巡回より先に終わりうるため、ターンを始める時の通知でも呼ぶ。 pyfltr: allow-comment(判断の理由)"""
        if self.session is not None and self.session.child_reader is None:
            self.manager.track_children(self.session)

    def finish(self, session: SessionState, *, unread: bool = False) -> None:
        payload = {**terminal_result_payload(session), "label": session.label}
        if session.switched_from_candidates:
            payload["excluded_candidates"] = session.switched_from_candidates
        agents_db.update(
            self.connection,
            self.agent_id,
            conv_id=self.conv_id,
            opening=self.opening,
            resume=_CODEC.encode(SessionResumeState.from_session(session)),
        )
        agents_db.finish_turn(
            self.connection,
            self.agent_id,
            turn_seq=session.turn_seq,
            row=self.row(session) | ({"status": "running"} if unread else {}),
            result=None if self.returned_turn == session.turn_seq else payload,
            state="closed" if self.closing else "active" if unread else "done",
            answers=self._take_answers(),
        )

    def _take_answers(self) -> dict[int, dict[str, Any]]:
        answers, self.answers = self.answers, {}
        return answers

    def _close(self, answers: agents_db.Answers) -> None:
        self.closing = True
        agents_db.update(self.connection, self.agent_id, state="closed", answers=answers)

    def fail(self, message: str) -> None:
        refusal = {"error": {"type": "RunnerFailed", "message": message}}
        recorded = None if self.conv_id is None else self._recorded
        for request in agents_db.open_requests(self.connection, self.agent_id):
            if request["kind"] == "replace":
                self._revert(request["id"], json.loads(request["body"]), refusal["error"])
        row = json.loads((agents_db.agent(self.connection, self.agent_id) or self.agent)["row"])
        row.update(status="failed", updated_at=agents_db.now(), finalized_at=agents_db.now(), turn_seq=row["turn_seq"] + 1)
        payload = {**runner_answers.without_session(row), "error": {"message": message}}
        agents_db.finish_turn(
            self.connection,
            self.agent_id,
            turn_seq=row["turn_seq"],
            row=row,
            result=payload,
            answers={
                request["id"]: runner_answers.unfinished(request, refusal, recorded)
                for request in agents_db.open_requests(self.connection, self.agent_id)
            },
        )

    def _missing_credentials(self) -> ActionableError | None:
        if not self.absent or self.session is not None:
            return None
        opening = self.conv_id is None or self._opening()
        agent = agents_db.agent(self.connection, self.agent_id) or self.agent
        if not opening and json.loads(agent["row"])["engine"] != "claude":
            return None
        error = ActionableError(
            _WITHOUT_CREDENTIALS.format(names="、".join(self.absent)), next_action=_WITHOUT_CREDENTIALS_NEXT
        )
        delivery_class.mark(error, delivery_class.REJECTED)
        return error

    def _refusal(self, error: ActionableError) -> dict[str, Any]:
        return {**runner_answers.error_payload(error), caller_credentials.MISSING: self.absent}

    @contextlib.contextmanager
    def _new_conversation(self, message_id: int | None) -> Generator[None]:
        token = opening_guard.STOPPED.set(self.stopped)
        self.manager.request_id = message_id
        self.manager.opening = True
        try:
            yield
        finally:
            opening_guard.STOPPED.reset(token)
            self.manager.request_id = None
            self.manager.opening = False
            self.stopped.clear()

    async def _start(self, message_id: int, launch: Mapping[str, Any]) -> None:
        if (refused := self._missing_credentials()) is not None:
            self._close({message_id: {"error": self._refusal(refused)}})
            return
        agents_db.take(self.connection, message_id, self.run_id)
        self.opening = message_id
        try:
            response = await self._launch(message_id, launch)
        except Exception as error:  # noqa: BLE001 -- 失敗は起動した側へ返す
            if not isinstance(error, ActionableError) or operation_results.failure_result(error) not in {
                "invalid_input",
                "authorization_denied",
                "quota_exhausted",
            }:
                _LOG.warning("runner_start_failed agent=%s error=%s", self.agent_id, type(error).__name__)
            self._close({message_id: {"error": runner_answers.error_payload(error)}})
            return
        self._opened(message_id, response, self.agent["cwd"])

    async def _launch(self, message_id: int, launch: Mapping[str, Any]) -> Mapping[str, Any]:
        profile = launch.get("startup_profile")
        document = launch.get("startup_document")
        with (
            self._new_conversation(message_id),
            startup_features.selection(profile),
            state.MODEL_OVERRIDE_RECORD.set(launch.get("model_override_record")),
            manager_start.CLAUDE_QUOTA_OVERRIDE.set(launch.get("claude_quota_override")),
            manager_start.PAYG_ONLY_ENGINES.set(frozenset(launch.get("payg_only_engines") or ())),
        ):
            return await self.manager.start(
                launch["model_type"],
                launch["prompt"],
                self.agent["cwd"],
                launch_kind=launch["mode"],
                label=launch.get("label"),
                excluded_candidates={
                    (engine, model, effort): reason for engine, model, effort, reason in launch.get("excluded_candidates") or ()
                },
                startup_document=None if document is None else pathlib.Path(document),
                startup_inputs=launch.get("startup_inputs"),
                explicit_role_model=bool(launch.get("explicit_role_model")),
            )

    def _opened(self, message_id: int, response: Mapping[str, Any], cwd: str) -> None:
        self.conv_id = response["session_id"]
        self.save(force=True)
        agents_db.answer(
            self.connection,
            message_id,
            {**response, "session_id": self.agent_id, "root_session_id": self.agent["owner_root"], "cwd": cwd},
        )

    async def _replace(self, message_id: int) -> None:
        self._restore()
        previous = self.conv_id
        assert previous is not None
        if (body := agents_replacement.take_replacement(self.connection, message_id, self.run_id)) is None:
            return
        if (refused := self._missing_credentials()) is not None:
            self._revert(message_id, body, self._refusal(refused))
            return
        self.opening = message_id
        options = dict(body["options"])
        cwd = self.agent["cwd"]
        try:
            if body.get("fresh"):
                options["prompt"] += agents_replacement.carried_section(self.connection, body["carried"])
                response = await self._launch(message_id, options)
            else:
                options.pop("reply_awaited", None)
                with self._new_conversation(message_id):
                    response = await self.manager.start_handoff(previous, **options)
                cwd = response["cwd"]
        except Exception as error:  # noqa: BLE001 -- 失敗は交代を頼んだ側へ返す
            _LOG.warning("runner_replacement_failed agent=%s error=%s", self.agent_id, type(error).__name__)
            self._revert(message_id, body, runner_answers.error_payload(error))
            return
        self.manager.expired_sessions.pop(previous, None)
        self._opened(message_id, response, cwd)

    async def _give_way(self, message_id: int) -> None:
        """次のランナーは頼んだ側のバージョンと環境で始まるため、新しい会話はここでは始めない。
        pyfltr: allow-comment(判断の理由)
        """
        session = self.session
        if session is not None:
            session.unstarted_switch_attempted = True
        if session is not None and not session.result_available:
            if not agents_replacement.begin_stopping(self.connection, message_id):
                return
            try:
                await self.manager.kill(session.session_id, state.DEFAULT_KILL_TIMEOUT)
            except Exception as error:  # noqa: BLE001 -- 失敗は交代を頼んだ側へ返す
                if session.result_available:
                    self.yields = True
                    return
                agents_db.answer(self.connection, message_id, {"error": runner_answers.error_payload(error)})
                return
        self.yields = True

    def _revert(self, message_id: int, body: Mapping[str, Any], error: Mapping[str, Any]) -> None:
        self.opening, self.conv_id = None, body["previous"]["conv_id"]
        agents_db.update(
            self.connection,
            self.agent_id,
            state="done",
            engine_pid=None,
            engine_start=None,
            answers={message_id: {"error": error}},
            **body["previous"],
        )
        self.yields = True
        self.agent = agents_db.agent(self.connection, self.agent_id) or self.agent

    def _ends_with_unread(self) -> bool:
        return bool(self.unread) and self.session is not None and self.session.result_available

    async def _unread_prompts(self, session: SessionState) -> tuple[str, ...] | None:
        return await unread_sends.prompts(self.connection, session, self.unread)

    async def _confirm_read(self, session: SessionState, before: Mapping[int, unread_sends.Outcome] | None = None) -> None:
        continues = session.status == "completed" and not self.answers and not self.closing and not self.yields
        left = False
        for message_id, outcome in (await unread_sends.outcomes(session, self.unread)).items():
            if continues and (outcome if before is None else before[message_id]) != "read":
                left = True
            elif outcome == "missing" and self.yields:
                agents_db.untake(self.connection, message_id)
            elif outcome == "missing":
                reason = runner_answers.FAILED if session.status == "failed" else runner_answers.STOPPED
                self.answers[message_id] = runner_answers.undelivered(self.agent_id, reason)
            else:
                self.answers[message_id] = {"delivery": "steered", "label": session.label}
        self.finish(session, unread=left)
        self.reruns = left or not self.closing and not self.yields

    async def _send(self, requests: list[sqlite3.Row], *, continues: bool) -> None:
        if self._ends_with_unread():
            return
        self._restore()
        assert self.conv_id is not None
        if (refused := self._missing_credentials()) is not None:
            self.yields = True
            self._answer_sends(requests, {"error": self._refusal(refused)})
            return
        if continues:
            # take後に止まると、次のランナーは保存した会話から追送と直前の結果を復元する。
            # pyfltr: allow-comment(判断の理由)
            self.save(force=True)
        else:
            self._settle()
        session = self.session
        turn = None if session is None else session.turn_seq
        candidates, requests = requests, []
        for request in candidates:
            if agents_db.take(self.connection, request["id"], self.run_id):
                requests.append(request)
            else:
                # 終わり際のフックが先に引き取った追送を、送る途中とみなし続けない。 pyfltr: allow-comment(判断の理由)
                self.tasks.pop(request["id"], None)
        if not requests:
            return
        first, *later = requests
        body = json.loads(first["body"])
        recorded = bool(body.get("contract_recorded"))
        self.reopening = session is None or session.result_available
        if self.reopening and not continues:
            agents_db.update(self.connection, self.agent_id, state="active")
        token = opening_guard.STOPPED.set(self.stopped)
        self.manager.request_id = first["id"]
        self.manager.batched = tuple(map(unread_sends.marked, later))
        try:
            response = await self.manager.send_message(
                self.conv_id,
                subagent_contract.mark_contract_update(body["prompt"]) if recorded else body["prompt"],
                contract_changes=None if recorded else body.get("contract_changes"),
                new_assignment=bool(body.get("new_assignment")),
            )
        except TimeoutError:
            if self.session is None:
                raise
            self.unread.update(request["id"] for request in requests)
            return
        except Exception as error:  # noqa: BLE001 -- 失敗は送った側へ返す
            stopped = isinstance(error.__cause__, opening_guard.OpeningStopped)
            refusal = (
                runner_answers.undelivered(self.agent_id, runner_answers.STOPPED)
                if stopped
                else {"error": runner_answers.error_payload(error)}
            )
            if self.session is None:
                self.answers.update({request["id"]: refusal for request in requests})
            else:
                self._answer_sends(requests, refusal)
            return
        else:
            if response.get("delivery") == "reply_handoff_required":
                response["handoff_from"] = self.agent_id
            previous = response.pop("previous_result", None)
            # 記録の待ちの間に届いた中断の印も下で消す。残すと、後の追送が始まる前に取りやめになる。
            # pyfltr: allow-comment(判断の理由)
            batched = {} if self.session is None else await self._record_later(self.session, later, response)
        finally:
            opening_guard.STOPPED.reset(token)
            self.manager.request_id = None
            self.manager.batched = ()
            self.stopped.clear()
        if (
            self.session is not None
            and turn == self.returned_turn != self.session.turn_seq
            and any(map(self._busy, agents_db.STOPS))
        ):
            # 中断は、この追送が始めたターンを止めて答えるため、先に終わったターンの結果は別に残す。
            # pyfltr: allow-comment(判断の理由)
            self.returned_turn = self.session.turn_seq
        if self.session is None:
            self.answers.update({request["id"]: response for request in requests})
            return
        if (
            previous
            and not continues
            and turn is not None
            and turn != self.returned_turn
            and not result_projection.is_finalized_wait_statement(previous)
        ):
            payload = {**terminal_result_payload(self.session), **previous, "turn_seq": turn, "label": self.session.label}
            agents_db.add_result(self.connection, self.agent_id, turn, payload)
        self.save(force=True)
        for message_id, answer in {first["id"]: response, **batched}.items():
            if response.get("delivery") == "steered":
                self.unread.add(message_id)
                agents_db.acknowledge(self.connection, message_id, answer)
            else:
                agents_db.answer(self.connection, message_id, answer)

    def _answer_sends(self, requests: list[sqlite3.Row], response: Mapping[str, Any]) -> None:
        for request in requests:
            agents_db.answer(self.connection, request["id"], response)

    async def _record_later(
        self, session: SessionState, requests: list[sqlite3.Row], first: Mapping[str, Any]
    ) -> dict[int, dict[str, Any]]:
        """1回の入力へまとめた2件目からの追送も、1件ずつ送った時と同じく会話の追送と起動依頼へ残す。
        pyfltr: allow-comment(判断の理由)
        """
        answers = {}
        for request in requests:
            body = json.loads(request["body"])
            answer: Any = {key: value for key, value in first.items() if key != "warnings"}
            answers[request["id"]] = answer
            if answer["delivery"] == "reply_handoff_required":
                continue
            if answer["delivery"] != "reply_failed":
                session.followup_prompts += (body["prompt"],)
            if (changes := body.get("contract_changes")) and not body.get("contract_recorded"):
                launch_prompt = session.prompt if session.launch_kind != "shell" else ""
                await subagent_contract.record_followup(answer, changes, launch_prompt)
                agents_db.record_contract(self.connection, request["id"])
            if answer["delivery"] == "reply_started":
                # ターンを始めたのは最初の追送だけである。同じ値を返すと、交代で前の追送が後任へ渡らない。
                # pyfltr: allow-comment(判断の理由)
                answer["delivery"] = "steered"
        return answers

    def _settle(self) -> None:
        if self.session is not None and self.session.result_available:
            self.finish(self.session)

    async def _interrupt(self, message_id: int, body: Mapping[str, Any], *, close: bool) -> None:
        session = self.session
        if session is not None:
            session.unstarted_switch_attempted = True
        # 追送が会話を始め直している間は、終わったかを排他の後に決める。 pyfltr: allow-comment(判断の理由)
        if session is None or session.result_available and not session.turn_control_lock.locked():
            if session is None:
                status = json.loads((agents_db.agent(self.connection, self.agent_id) or self.agent)["row"])["status"]
            else:
                status = session.status
            self.closing |= close
            answer = {"status": status, "kill_requested": False}
            if session is None and not self.closing:
                agents_db.answer(self.connection, message_id, answer)
            else:
                self.answers[message_id] = answer
            return
        turn = session.turn_seq
        self.returned_turn = turn
        if self._busy("send"):
            # 届ける途中の追送に、止めた会話を開き直させない。 pyfltr: allow-comment(判断の理由)
            self.stopped.set()
        try:
            response = await self.manager.kill(
                session.session_id, body.get("timeout", state.DEFAULT_KILL_TIMEOUT), force=bool(body.get("force"))
            )
        except Exception as error:  # noqa: BLE001 -- 失敗は中断した側へ返す
            self.returned_turn = None
            agents_db.answer(self.connection, message_id, {"error": runner_answers.error_payload(error)})
            return
        self.closing |= close
        if session.result_available:
            self.returned_turn = session.turn_seq
        if response["status"] not in state.TERMINAL_STATUSES:
            self.returned_turn = None
            agents_db.acknowledge(self.connection, message_id, response)
        self.answers[message_id] = dict(response)

    async def _effort(self, message_id: int, body: Mapping[str, Any]) -> None:
        try:
            deadline = await asyncio.to_thread(_effort_deadline, body)

            def check_deadline() -> None:
                if deadline <= time.monotonic() or "deadline_file" in body and not pathlib.Path(body["deadline_file"]).exists():
                    raise ValueError("変更を頼んだ側の待つ時間が過ぎたため、変えていない")

            check_deadline()
            self._restore()
            assert self.conv_id is not None
            session = self.session or self.manager.expired_sessions[self.conv_id]
            levels = await effort_control.supported_levels(session, self.manager._effort_catalog, deadline)
            actor = self.conv_id if body["actor"] == self.agent_id else body["actor"]
            if isinstance(session, SessionState):
                async with session.turn_control_lock:
                    check_deadline()
                    response = await effort_control.change(
                        session, body["direction"], actor, levels, self.manager._apply_effort, deadline
                    )
            else:
                check_deadline()
                resume, response = effort_control.change_ended(session, body["direction"], actor, levels)
                self.manager.expired_sessions[self.conv_id] = resume
                row = json.loads((agents_db.agent(self.connection, self.agent_id) or self.agent)["row"])
                agents_db.update(
                    self.connection, self.agent_id, resume=_CODEC.encode(resume), row={**row, "effort": resume.effort}
                )
        except Exception as error:  # noqa: BLE001 -- 失敗は頼んだ側へ返す
            agents_db.answer(self.connection, message_id, {"error": runner_answers.error_payload(error)})
            return
        agents_db.answer(self.connection, message_id, response)

    def _restore(self) -> None:
        if self.conv_id is None or self.session is not None or self.conv_id in self.manager.expired_sessions:
            return
        agent = agents_db.agent(self.connection, self.agent_id) or self.agent
        resume = peer_sessions.decode_resume(agent)
        assert resume is not None
        self.manager.expired_sessions[self.conv_id] = resume

    def _opening(self) -> bool:
        return any(self._busy(kind) for kind in agents_db.OPENINGS)

    def _busy(self, name: str) -> bool:
        return any(task.get_name() == name and not task.done() for task in self.tasks.values())

    def _recorded(self, message_id: int) -> bool | None:
        assert self.conv_id is not None
        return conversation_inputs.recorded(json.loads(self.agent["row"])["engine"], self.conv_id, message_id)


def _effort_deadline(body: Mapping[str, Any]) -> float:
    if "deadline_file" not in body:
        return time.monotonic() + body["deadline"] - time.time()
    try:
        with pathlib.Path(body["deadline_file"]).open("r+b") as handle:
            file_lock.acquire_until(handle, time.monotonic() + 30)
            expires = handle.read()
    except FileNotFoundError:
        return 0.0
    return time.monotonic() + float(expires) - time.time() if expires else 0.0
