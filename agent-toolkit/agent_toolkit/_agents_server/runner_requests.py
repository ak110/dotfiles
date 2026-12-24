"""担当のプロセスが受けた依頼（起動・交代・追送・中断・段の変更）を1件ずつ処理し、結果をDBへ確定する。  pyfltr: allow-comment

依頼を受け取る順序と、落ちた後の回復は`runner.py`が扱う。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import pathlib
import sqlite3
import time
from collections.abc import Generator, Mapping
from typing import Any

from agent_toolkit._agents_server import (
    admission,
    caller_credentials,
    conversation_inputs,
    effort_control,
    manager_start,
    peer_sessions,
    result_projection,
    runner_answers,
    service_state,
    state,
    status_rows,
    unread_sends,
)
from agent_toolkit._agents_server.runner_manager import RunnerManager
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._agents_server.state_resume import SessionResumeState, terminal_result_payload
from agent_toolkit._common import (
    agents_db,
    agents_replacement,
    delivery_class,
    runtime_environment,
    startup_features,
)
from agent_toolkit._common.next_action import ActionableError

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")
SAVE_SECONDS = 2.0
"""進み具合を保存する最短の間隔。出来事ごとに書くと、担当の数だけDBの書き込みが増える。  pyfltr: allow-comment"""
_REGISTERED_FIELDS = (
    "startup_profile",
    "model_override_record",
    "task_role",
    "explicit_role_model",
    "claude_connection",
    "gemini_connection",
    "codex_model_provider",
    "turn_id",
)
"""登録簿の担当と同じ判定（課金、レーン、交代）に使うため、公開用の行へ加える項目。  pyfltr: allow-comment"""
_CODEC = service_state._StateCodec()
_WITHOUT_CREDENTIALS = (
    "この会話はClaudeの認証を環境変数か`--settings`で受け取って動くが、値（{names}）が担当のプロセスに届いていない。"
    "値はDBに残さないため、起動した側から受け取れない再開では使えない。別の課金先へ替えずに止めた"
)
_WITHOUT_CREDENTIALS_NEXT = (
    "同じ値を持つセッションから`send_message`で同じ依頼を送り直す。値を持つセッションがなければ、新しい担当を起動する"
)


class RequestHandler:
    """担当1人の状態と、依頼の種類ごとの処理。  pyfltr: allow-comment"""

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
        """この実行に届いていない、Claudeの課金先を決める値の名前。  pyfltr: allow-comment"""
        absent = sorted(set(caller.get("withheld", ())).difference(given))
        settings = given.pop(caller_credentials.SETTINGS, None) or caller.get("parent_settings")
        environment = {
            **caller["environment"],
            **given,
            agents_db.AGENT_ENV: self.agent_id,
            agents_db.RUN_ENV: run_id,
        }
        self.caller = runtime_environment.CallerContext(environment, pathlib.Path(caller["cwd"]), parent_settings=settings)
        self.manager = RunnerManager(agent, connection, environment)
        self.manager.on_started = self._started
        self.manager.unread = self._unread_prompts
        self.manager.absent = tuple(absent)
        self.opening: int | None = None
        """今の会話を始めている依頼の番号。  pyfltr: allow-comment"""
        self.conv_id: str | None = agent["conv_id"]
        self.newest_message: int = dict(agent).get("newest_message") or 0
        """この実行を始めた時の最後の依頼。後から届いた交代は次のrunnerに任せる。  pyfltr: allow-comment"""
        self.tasks: dict[int, asyncio.Task[None]] = {}
        self.switching: asyncio.Task[None] | None = None
        """始まる前に断られた担当を、次の候補で始め直す処理。  pyfltr: allow-comment"""
        self.gone = asyncio.Event()
        self.reopening = False
        """最後に受けた追送が、終わった会話を開き直すものか。  pyfltr: allow-comment

        処理を始める前に読んだ中断も待たせるため、受けた時に決める。
        """
        self.closing = False
        self.stopped = False
        """エンジンが止まったと確かめたか。この後の後始末の失敗は、記録した結果に影響させない。  pyfltr: allow-comment"""
        self.yields = False
        """残りの依頼を次のrunnerに任せるか。交代と、資格情報の不足で真にする。  pyfltr: allow-comment"""
        self.unread: set[int] = set()
        """動作中の担当へ届けて、読まれたと確かめていない追送。確かめるまでDBでは済みにしない。  pyfltr: allow-comment"""
        self.reruns = False
        """残りの依頼を、同じプロセスの次の実行に任せるか。  pyfltr: allow-comment"""
        self.answers: dict[int, dict[str, Any]] = {}
        """中断と破棄の返答。担当の状態と同じ書き込みで確定するまで預かる。  pyfltr: allow-comment"""
        self.returned_turn: int | None = None
        """中断した側へ結果を返したturn。起動した側へ同じ結果を届け直さない。  pyfltr: allow-comment"""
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
        session = self.session
        if session is None or not force and (not self._dirty or time.monotonic() - self._saved_at < SAVE_SECONDS):
            return
        executor = session.executor_process
        agents_db.update(
            self.connection,
            self.agent_id,
            state="active",
            conv_id=self.conv_id,
            opening=self.opening,
            row=self.row(session),
            resume=_CODEC.encode(SessionResumeState.from_session(session)),
            engine_pid=None if executor is None else executor.pid,
            engine_start=None if executor is None else executor.create_time,
        )
        self._dirty = False
        self._saved_at = time.monotonic()

    def _touched(self, _session_id: str) -> None:
        self._dirty = True

    def finish(self, session: SessionState, *, unread: bool = False) -> None:
        """turnの終わりを確定する。`unread`は、読まれていない追送で同じ会話を続ける時に指定する。  pyfltr: allow-comment"""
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
        """今の会話か新しい会話を、起動した側と同じ課金先で動かせない時の誤りを返す。  pyfltr: allow-comment

        Claude以外のエンジンの会話の続きは、Claudeの認証を使わないため対象にしない。
        """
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
        """会話を始める間、同時に動く数の空きを待つ起動を中断の依頼で取り消せるようにする。  pyfltr: allow-comment"""
        token = admission.CALLER_GONE.set(self.gone)
        self.manager.request_id = message_id
        self.manager.opening = True
        try:
            yield
        finally:
            admission.CALLER_GONE.reset(token)
            self.manager.request_id = None
            self.manager.opening = False
            self.gone.clear()

    async def _start(self, message_id: int, launch: Mapping[str, Any]) -> None:
        if (refused := self._missing_credentials()) is not None:
            self._close({message_id: {"error": self._refusal(refused)}})
            return
        agents_db.take(self.connection, message_id, self.run_id)
        self.opening = message_id
        try:
            response = await self._launch(message_id, launch)
        except Exception as error:  # noqa: BLE001 -- 失敗は起動した側へ返す
            _LOG.warning("runner_start_failed agent=%s error=%s", self.agent_id, type(error).__name__)
            self._close({message_id: {"error": runner_answers.error_payload(error)}})
            return
        self._opened(message_id, response, self.agent["cwd"])

    async def _launch(self, message_id: int, launch: Mapping[str, Any]) -> Mapping[str, Any]:
        """起動の依頼どおりに、新しい会話を始める。  pyfltr: allow-comment"""
        profile = launch.get("startup_profile")
        document = launch.get("startup_document")
        with (
            self._new_conversation(message_id),
            startup_features.selection(profile),
            state.MODEL_OVERRIDE_RECORD.set(launch.get("model_override_record")),
            manager_start.CLAUDE_QUOTA_OVERRIDE.set(launch.get("claude_quota_override")),
            manager_start.PAYG_ONLY_ENGINES.set(frozenset(launch.get("payg_only_engines") or ())),
            admission.REPLY_AWAITED.set(launch.get("reply_awaited", True)),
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
        """終わった会話を新しい会話へ替える。担当のIDと、起動した子との対応は変わらない。  pyfltr: allow-comment"""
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
                with (
                    self._new_conversation(message_id),
                    admission.REPLY_AWAITED.set(options.pop("reply_awaited", True)),
                ):
                    response = await self.manager.start_handoff(previous, **options)
                cwd = response["cwd"]
        except Exception as error:  # noqa: BLE001 -- 失敗は交代を頼んだ側へ返す
            _LOG.warning("runner_replacement_failed agent=%s error=%s", self.agent_id, type(error).__name__)
            self._revert(message_id, body, runner_answers.error_payload(error))
            return
        self.manager.expired_sessions.pop(previous, None)
        self._opened(message_id, response, cwd)

    async def _give_way(self, message_id: int) -> None:
        """この実行の間に届いた交代を、次のrunnerに任せて終わる。動作中のturnは先に止める。

        次のrunnerは頼んだ側の版と環境で始まるため、新しい会話はここでは始めない。  pyfltr: allow-comment
        """
        session = self.session
        if session is not None:
            # 利用上限で断られた会話を、次の候補で始め直さない。  # pyfltr: allow-comment
            session.unstarted_switch_attempted = True
        if session is not None and not session.result_available:
            try:
                await self.manager.kill(session.session_id, state.DEFAULT_KILL_TIMEOUT)
            except Exception as error:  # noqa: BLE001 -- 失敗は交代を頼んだ側へ返す
                if session.result_available:
                    # turnは止まり、返答を作る所だけが失敗した。返答は使わない。  # pyfltr: allow-comment
                    self.yields = True
                    return
                previous = json.loads(agents_db.message(self.connection, message_id)["body"])["previous"]
                answers = {message_id: {"error": runner_answers.error_payload(error)}}
                agents_db.update(self.connection, self.agent_id, caller=previous["caller"], answers=answers)
                return
        self.yields = True

    def _revert(self, message_id: int, body: Mapping[str, Any], error: Mapping[str, Any]) -> None:
        """失敗を返す交代で、途中まで始めた会話を捨て、前の会話で終わった担当へ戻す。  pyfltr: allow-comment"""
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
        """終わったturnの追送が読まれたかを、まだ確かめていないか。  pyfltr: allow-comment"""
        return bool(self.unread) and self.session is not None and self.session.result_available

    async def _unread_prompts(self, session: SessionState) -> tuple[str, ...] | None:
        return await unread_sends.prompts(self.connection, session, self.unread)

    async def _confirm_read(self, session: SessionState, before: Mapping[int, unread_sends.Outcome] | None = None) -> None:
        """終わったturnへ届けた追送が読まれたかを確かめ、読まれていなければ次の実行で同じ会話を続ける。  pyfltr: allow-comment

        エンジンを止めた後に呼ぶ。`before`は、エンジンを途中で止めた時に、止める前の扱いを渡す。
        止めた担当と失敗で終わった担当は続けず、記録にない追送の未配送を送った側へ返す。
        交代で止めた担当では、記録にない追送を残し、新しい会話へ渡す。
        """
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

    async def _send(self, message_id: int, body: Mapping[str, Any]) -> None:
        if self._ends_with_unread():
            return
        self._restore()
        assert self.conv_id is not None
        if (refused := self._missing_credentials()) is not None:
            self.yields = True
            agents_db.answer(self.connection, message_id, {"error": self._refusal(refused)})
            return
        self._settle()
        session = self.session
        turn = None if session is None else session.turn_seq
        agents_db.take(self.connection, message_id, self.run_id)
        self.reopening = session is None or session.result_available
        if self.reopening:
            agents_db.update(self.connection, self.agent_id, state="active")
        token = admission.CALLER_GONE.set(self.gone)
        self.manager.request_id = message_id
        try:
            response = await self.manager.send_message(
                self.conv_id,
                body["prompt"],
                contract_changes=body.get("contract_changes"),
                new_assignment=bool(body.get("new_assignment")),
                excludes_admission_wait=True,
            )
        except TimeoutError:
            if self.session is None:
                # 会話を開き終えていない。次の実行が、会話の記録と照らして送り直すか続ける。  # pyfltr: allow-comment
                raise
            self.unread.add(message_id)
            return
        except Exception as error:  # noqa: BLE001 -- 失敗は送った側へ返す
            stopped = isinstance(error.__cause__, admission.CallerGone)
            refusal = {
                message_id: runner_answers.undelivered(self.agent_id, runner_answers.STOPPED)
                if stopped
                else {"error": runner_answers.error_payload(error)}
            }
            if self.session is None:
                agents_db.update(self.connection, self.agent_id, state="done", answers=refusal)
            else:
                agents_db.answer(self.connection, message_id, refusal[message_id])
            return
        finally:
            admission.CALLER_GONE.reset(token)
            self.manager.request_id = None
            self.gone.clear()
        if response.get("delivery") == "reply_handoff_required":
            response["handoff_from"] = self.agent_id
        previous = response.pop("previous_result", None)
        if self.session is None:
            # 配送できず会話も開かなかった。動作中のままにすると、続きの指示を送り続ける。  # pyfltr: allow-comment
            agents_db.update(self.connection, self.agent_id, state="done", answers={message_id: response})
            return
        if (
            previous
            and turn is not None
            and turn != self.returned_turn
            and not result_projection.is_finalized_wait_statement(previous)
        ):
            # 渡す間に前のturnが終わった。結果は次のturnの始まりで会話から消えるため、ここで残す。  # pyfltr: allow-comment
            payload = {**terminal_result_payload(self.session), **previous, "turn_seq": turn, "label": self.session.label}
            agents_db.add_result(self.connection, self.agent_id, turn, payload)
        self.save(force=True)
        if response.get("delivery") == "steered":
            self.unread.add(message_id)
            agents_db.acknowledge(self.connection, message_id, response)
        else:
            agents_db.answer(self.connection, message_id, response)

    def _settle(self) -> None:
        """次のturnを始める前に、終わったturnの結果を起動した側へ届く形で残す。  pyfltr: allow-comment"""
        if self.session is not None and self.session.result_available:
            self.finish(self.session)

    async def _interrupt(self, message_id: int, body: Mapping[str, Any], *, close: bool) -> None:
        session = self.session
        if session is not None:
            # 後で利用上限で断られても、次の候補で始め直さない。中断が時間切れでも同じ。  # pyfltr: allow-comment
            session.unstarted_switch_attempted = True
        if session is None or session.result_available:
            if session is None:
                status = json.loads((agents_db.agent(self.connection, self.agent_id) or self.agent)["row"])["status"]
            else:
                status = session.status
            self.closing |= close
            answer = {"status": status, "kill_requested": False}
            if session is None and not self.closing:
                # 確定を待つturnがない。預かると、次の追送で始まるturnの終わりまで返らない。  # pyfltr: allow-comment
                agents_db.answer(self.connection, message_id, answer)
            else:
                self.answers[message_id] = answer
            return
        turn = session.turn_seq
        self.returned_turn = turn
        if self._busy("send"):
            # 届ける途中の追送に、止めた会話を開き直させない。  # pyfltr: allow-comment
            self.gone.set()
        try:
            response = await self.manager.kill(
                session.session_id, body.get("timeout", state.DEFAULT_KILL_TIMEOUT), force=bool(body.get("force"))
            )
        except Exception as error:  # noqa: BLE001 -- 失敗は中断した側へ返す
            self.returned_turn = None
            agents_db.answer(self.connection, message_id, {"error": runner_answers.error_payload(error)})
            return
        self.closing |= close
        if response["status"] not in state.TERMINAL_STATUSES:
            # 終わりを待たない中断（`timeout`が0）は結果を持たないため、結果は待機で届ける。  # pyfltr: allow-comment
            # 依頼は終わりまで残し、途中で落ちても中断を続ける。  # pyfltr: allow-comment
            self.returned_turn = None
            agents_db.acknowledge(self.connection, message_id, response)
        self.answers[message_id] = dict(response)

    async def _effort(self, message_id: int, body: Mapping[str, Any]) -> None:
        """段を次のturnから変える。終わった担当では、次に再開する時の段を変える。  pyfltr: allow-comment"""
        try:
            deadline = time.monotonic() + body["deadline"] - time.time()
            if deadline <= time.monotonic():
                raise ValueError("変更を頼んだ側の待つ時間が過ぎたため、変えていない")
            self._restore()
            assert self.conv_id is not None
            session = self.session or self.manager.expired_sessions[self.conv_id]
            levels = await effort_control.supported_levels(session, self.manager._effort_catalog, deadline)
            actor = self.conv_id if body["actor"] == self.agent_id else body["actor"]
            if isinstance(session, SessionState):
                async with session.turn_control_lock:
                    response = await effort_control.change(
                        session, body["direction"], actor, levels, self.manager._apply_effort, deadline
                    )
            else:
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
        """前のrunnerが終えた会話を、同じ設定で続けられる状態へ戻す。  pyfltr: allow-comment"""
        if self.conv_id is None or self.session is not None or self.conv_id in self.manager.expired_sessions:
            return
        agent = agents_db.agent(self.connection, self.agent_id) or self.agent
        resume = peer_sessions.decode_resume(agent)
        assert resume is not None
        # 会話を動かさずに終えた担当（失敗、落ちた後の中断）では、`resume`は動作中のまま残る。  # pyfltr: allow-comment
        row = json.loads(agent["row"])
        ended = {"status": row["status"], "turn_seq": row["turn_seq"], "finalized_at": row.get("finalized_at")}
        # 前のturnの結果はDBから届けるため、追送の応答へは載せない。  # pyfltr: allow-comment
        resume = dataclasses.replace(resume, **ended, result_delivered=True, retention_deadline=None)
        self.manager.expired_sessions[self.conv_id] = resume

    def _opening(self) -> bool:
        return any(self._busy(kind) for kind in agents_db.OPENINGS)

    def _busy(self, name: str) -> bool:
        return any(task.get_name() == name and not task.done() for task in self.tasks.values())

    def _recorded(self, message_id: int) -> bool | None:
        assert self.conv_id is not None
        return conversation_inputs.recorded(json.loads(self.agent["row"])["engine"], self.conv_id, message_id)
