"""担当1人を最後まで動かすプロセス。  pyfltr: allow-comment

1回の起動で担当1人のエンジンを持ち、依頼（起動・追送・中断・破棄）をDBから受け取り、結果をDBへ確定して終わる。
管理サービスとは状態も接続も共有しないため、配布物の更新と管理サービスの交代は動作中の担当に影響しない。
裏のコマンド、子の担当、利用上限の解除を待つ間も同じプロセスが残り、待ちが済むと同じ会話を続ける。
落ちた時は、次のrunnerが同じ会話を続きから始める。元の依頼は送り直さない。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import pathlib
import sqlite3
import sys
import time
import uuid
from collections.abc import Mapping
from typing import Any, override

import psutil

from agent_toolkit._agents_server import (
    admission,
    backends,
    conversation_inputs,
    logging_config,
    result_contract,
    service_state,
    state,
    status_rows,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.resume_waits import has_pending_auto_resume_targets
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._agents_server.state_publication import add_touch_listener, remove_touch_listener
from agent_toolkit._agents_server.state_resume import SessionResumeState, terminal_result_payload
from agent_toolkit._common import (
    agents_db,
    delivery_class,
    environment_usage,
    plugin_root_leases,
    process_tree,
    runtime_environment,
    startup_features,
)
from agent_toolkit._common.next_action import ActionableError

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")

POLL_SECONDS = 0.2
SAVE_SECONDS = 2.0
"""進み具合を保存する最短の間隔。出来事ごとに書くと、担当の数だけDBの書き込みが増える。  pyfltr: allow-comment"""
MAX_FAILURES = 5
_CODEC = service_state._StateCodec()
_CONTINUE = (
    "この担当を動かすプロセスが途中で止まったため、同じ会話を続きから再開した。裏で動いていたコマンドも止まっている。\n"
    "この会話に残る操作と成果物を確かめ、済んだ操作を繰り返さずに残りを進め、所定の返却を返してください。"
)


_DELIVERED = frozenset({"steered", "reply_started"})


_LOST_START = "起動の途中で担当のプロセスが止まり、依頼が始まったかを確かめられないため、送り直していない"


def error_payload(error: BaseException) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": type(error).__name__, "message": str(error) or type(error).__name__}
    if isinstance(error, ActionableError):
        payload["next_action"] = error.next_action
        payload["delivery_class"] = delivery_class.classify(error)
    return payload


def stop_leftovers(run_id: str | None) -> list[str]:
    """前のrunnerの印を持つプロセスを止め、残ったものの説明を返す。  pyfltr: allow-comment

    残りが止まったと確かめる前に続きを始めると、同じ作業ツリーへ2つの会話が書く。
    """
    if not run_id:
        return []
    targets = []
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            if process.pid != os.getpid() and process.environ().get(agents_db.RUN_ENV) == run_id:
                targets.append(process)
    return [process_tree.describe(process) for process in process_tree.reclaim_processes(targets)]


class RunnerManager(AgentsServerManager):
    """1人の担当だけを持つmanager。登録簿と状態ファイルへは書かない。  pyfltr: allow-comment"""

    def __init__(self, agent: sqlite3.Row, connection: sqlite3.Connection, environment: Mapping[str, str]) -> None:
        super().__init__(status_writer=None, launcher_environment=environment)
        self._agent_id = agent["id"]
        self._owner_root = agent["owner_root"]
        self._launcher = agent["launcher"]
        self._connection = connection

    @override
    def _hands_off(self) -> bool:
        return False

    @override
    def launcher_session_id(self) -> str | None:
        return self._launcher

    @override
    def _backend(self, engine: str) -> backends.Backend:
        backend = self._backends.get(engine)
        if backend is None:
            backend = backends.create_backend(
                engine,
                self.sessions,
                self._condition,
                expire_session=self._expire_session,
                root_session_id=self._owner_root,
                log_directory=agents_db.event_log_directory(),
                validate_session_id=self._validate_session_id,
            )
            vars(backend)["_publish_registry"] = False
            self._backends[engine] = backend
        return backend

    @override
    async def _advance_pending_result(self, session: SessionState) -> None:
        """新しい側の子の終わりをDBから取り込み、続きは今までの再開の処理に任せる。  pyfltr: allow-comment"""
        collected = False
        for child in [key for key in session.live_child_session_ids if agents_db.is_agent_id(key)]:
            row = agents_db.agent(self._connection, child)
            if row is not None and (row["state"] in agents_db.OPEN_STATES or agents_db.open_requests(self._connection, child)):
                continue
            session.live_child_session_ids.discard(child)
            if agents_db.pending_reports(self._connection, [child]):
                session.record_child_completion(child)
            else:
                session.discard_child_completions((child,))
                collected = True
        pending = session.pending_result
        if (
            collected
            and pending is not None
            and not has_pending_auto_resume_targets(session)
            and not session.terminal_child_session_ids
            and not result_contract.is_session_wait_statement(session, pending.get("agent_message"))
        ):
            self._publish_pending_result(session)
            return
        await super()._advance_pending_result(session)


class Runner:
    def __init__(
        self, connection: sqlite3.Connection, agent: sqlite3.Row, run_id: str, withheld: Mapping[str, str] | None = None
    ) -> None:
        self.connection = connection
        self.agent = agent
        self.agent_id: str = agent["id"]
        self.run_id = run_id
        caller = json.loads(agent["caller"])
        environment = {
            **caller["environment"],
            **(withheld or {}),
            agents_db.AGENT_ENV: self.agent_id,
            agents_db.RUN_ENV: run_id,
        }
        self.caller = runtime_environment.CallerContext(
            environment, pathlib.Path(caller["cwd"]), parent_settings=caller.get("parent_settings")
        )
        self.manager = RunnerManager(agent, connection, environment)
        self.conv_id: str | None = agent["conv_id"]
        self.tasks: dict[int, asyncio.Task[None]] = {}
        self.gone = asyncio.Event()
        self.closing = False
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
        return {**status_rows._serialize_session(session), "session_id": self.agent_id}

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
            row=self.row(session),
            resume=_CODEC.encode(SessionResumeState.from_session(session)),
            engine_pid=None if executor is None else executor.pid,
            engine_start=None if executor is None else executor.create_time,
        )
        self._dirty = False
        self._saved_at = time.monotonic()

    def _touched(self, _session_id: str) -> None:
        self._dirty = True

    def finish(self, session: SessionState) -> None:
        payload = {**terminal_result_payload(session), "label": session.label}
        agents_db.update(
            self.connection,
            self.agent_id,
            conv_id=self.conv_id,
            resume=_CODEC.encode(SessionResumeState.from_session(session)),
        )
        agents_db.finish_turn(
            self.connection,
            self.agent_id,
            turn_seq=session.turn_seq,
            row=self.row(session),
            result=None if self.returned_turn == session.turn_seq else payload,
            state="closed" if self.closing else "done",
            answers=self._take_answers(),
        )

    def _take_answers(self) -> dict[int, dict[str, Any]]:
        answers, self.answers = self.answers, {}
        return answers

    def _close(self, answers: agents_db.Answers) -> None:
        self.closing = True
        agents_db.update(self.connection, self.agent_id, state="closed", answers=answers)

    def fail(self, message: str) -> None:
        for request in agents_db.open_requests(self.connection, self.agent_id):
            if request["kind"] == "send" and request["response"] is not None:
                self._report_undelivered(json.loads(request["body"])["prompt"], message)
        row = json.loads((agents_db.agent(self.connection, self.agent_id) or self.agent)["row"])
        row.update(status="failed", updated_at=agents_db.now(), finalized_at=agents_db.now(), turn_seq=row["turn_seq"] + 1)
        payload = {
            **{key: row.get(key) for key in ("status", "turn_seq", "finalized_at", "engine", "model", "effort", "model_type")},
            "agent_message": "",
            "label": row.get("label", ""),
            "error": {"message": message},
        }
        refusal = {"error": {"type": "RunnerFailed", "message": message}}
        agents_db.finish_turn(
            self.connection,
            self.agent_id,
            turn_seq=row["turn_seq"],
            row=row,
            result=payload,
            answers={request["id"]: refusal for request in agents_db.open_requests(self.connection, self.agent_id)},
        )

    async def _start(self, message_id: int, launch: Mapping[str, Any]) -> None:
        agents_db.take(self.connection, message_id, self.run_id)
        token = admission.CALLER_GONE.set(self.gone)
        profile = launch.get("startup_profile")
        try:
            with (
                startup_features.selection(profile),
                state.MODEL_OVERRIDE_RECORD.set(launch.get("model_override_record")),
            ):
                response = await self.manager.start(
                    launch["model_type"],
                    f"{launch['prompt']}\n{conversation_inputs.marker(message_id)}",
                    self.agent["cwd"],
                    launch_kind=launch["mode"],
                    label=launch.get("label"),
                )
        except Exception as error:  # noqa: BLE001 -- 失敗は起動した側へ返す
            _LOG.warning("runner_start_failed agent=%s error=%s", self.agent_id, type(error).__name__)
            self._close({message_id: {"error": error_payload(error)}})
            return
        finally:
            admission.CALLER_GONE.reset(token)
        self.conv_id = response["session_id"]
        self.save(force=True)
        agents_db.answer(
            self.connection,
            message_id,
            {**response, "session_id": self.agent_id, "root_session_id": self.agent["owner_root"], "cwd": self.agent["cwd"]},
        )

    async def _send(self, message_id: int, body: Mapping[str, Any], *, queued: bool) -> None:
        self._restore()
        assert self.conv_id is not None
        self._settle()
        session = self.session
        turn = None if session is None else session.turn_seq
        agents_db.take(self.connection, message_id, self.run_id)
        if session is None or session.result_available:
            agents_db.update(self.connection, self.agent_id, state="active")
        try:
            response = await self.manager.send_message(
                self.conv_id, f"{body['prompt']}\n{conversation_inputs.marker(message_id)}"
            )
        except Exception as error:  # noqa: BLE001 -- 失敗は送った側へ返す
            if queued:
                self._report_undelivered(body["prompt"], str(error))
            refusal = {message_id: {"error": error_payload(error)}}
            if self.session is None:
                agents_db.update(self.connection, self.agent_id, state="done", answers=refusal)
            else:
                agents_db.answer(self.connection, message_id, refusal[message_id])
            return
        previous = response.pop("previous_result", None)
        if queued and response["delivery"] not in _DELIVERED:
            self._report_undelivered(body["prompt"], str(response.get("error") or response["delivery"]))
        if self.session is None:
            # 配送できず会話も開かなかった。動作中のままにすると、続きの指示を送り続ける。  # pyfltr: allow-comment
            agents_db.update(self.connection, self.agent_id, state="done", answers={message_id: response})
            return
        if previous and turn is not None and turn != self.returned_turn:
            # 渡す間に前のturnが終わった。結果は次のturnの始まりで会話から消えるため、ここで残す。  # pyfltr: allow-comment
            payload = {**terminal_result_payload(self.session), **previous, "turn_seq": turn, "label": self.session.label}
            agents_db.add_result(self.connection, self.agent_id, turn, payload)
        self.save(force=True)
        agents_db.answer(self.connection, message_id, response)

    def _settle(self) -> None:
        """次のturnを始める前に、終わったturnの結果を起動した側へ届く形で残す。  pyfltr: allow-comment"""
        if self.session is not None and self.session.result_available:
            self.finish(self.session)

    def _report_undelivered(self, prompt: str, reason: str) -> None:
        """`queued`と答えた追送の失敗は、送った側が返答を待っていないため、待機で届く通知にする。  pyfltr: allow-comment"""
        body = (
            f"`queued`と答えた追送を配送できなかった。理由: {reason}\n"
            f"必要なら同じ本文を`send_message`で送り直す。本文: {prompt}"
        )
        agents_db.post(self.connection, self.agent_id, "notice", {"sent_at": agents_db.now(), "body": body})

    async def _interrupt(self, message_id: int, body: Mapping[str, Any], *, close: bool) -> None:
        session = self.session
        if session is None or session.result_available:
            row = json.loads((agents_db.agent(self.connection, self.agent_id) or self.agent)["row"])
            self.closing |= close
            self.answers[message_id] = {"status": row["status"], "kill_requested": False}
            return
        turn = session.turn_seq
        self.returned_turn = turn
        try:
            response = await self.manager.kill(session.session_id, body.get("timeout", state.DEFAULT_KILL_TIMEOUT))
        except Exception as error:  # noqa: BLE001 -- 失敗は中断した側へ返す
            self.returned_turn = None
            agents_db.answer(self.connection, message_id, {"error": error_payload(error)})
            return
        self.closing |= close
        self.answers[message_id] = dict(response)

    def _restore(self) -> None:
        """前のrunnerが終えた会話を、同じ設定で続けられる状態へ戻す。  pyfltr: allow-comment"""
        if self.conv_id is None or self.session is not None or self.conv_id in self.manager.expired_sessions:
            return
        agent = agents_db.agent(self.connection, self.agent_id) or self.agent
        resume = _CODEC.decode(json.loads(agent["resume"]))
        assert isinstance(resume, SessionResumeState)
        # 前のturnの結果はDBから届けるため、追送の応答へは載せない。  # pyfltr: allow-comment
        resume = dataclasses.replace(resume, result_delivered=True, retention_deadline=None)
        self.manager.expired_sessions[self.conv_id] = resume

    def _accept(self) -> None:
        requests = [row for row in agents_db.open_requests(self.connection, self.agent_id) if row["id"] not in self.tasks]
        starting = any(row["kind"] == "start" for row in agents_db.open_requests(self.connection, self.agent_id))
        for request in requests:
            body = json.loads(request["body"])
            match request["kind"]:
                case "start":
                    work = self._start(request["id"], body)
                case "send" if not starting and not self.closing and not self._busy("send"):
                    if not self._takes_input():
                        # 担当は次のturnで受け取る。DBに残すので、途中で落ちても失われない。  # pyfltr: allow-comment
                        if request["response"] is None:
                            agents_db.acknowledge(self.connection, request["id"], {"delivery": "queued"})
                        continue
                    work = self._send(request["id"], body, queued=request["response"] is not None)
                case "interrupt" | "close" if starting:
                    # 許可を待つ起動だけを取り消し、始まった起動は成立してから中断する。  # pyfltr: allow-comment
                    self.gone.set()
                    continue
                case "interrupt" | "close":
                    work = self._interrupt(request["id"], body, close=request["kind"] == "close" or bool(body.get("stop")))
                case _:
                    continue
            task = asyncio.create_task(work, name=request["kind"])
            self.tasks[request["id"]] = task

    def _takes_input(self) -> bool:
        session = self.session
        if session is None or session.terminal or session.awaiting_auto_resume:
            return True
        backend = backends.backend_class(session.engine)
        return backend is not None and backend.ACCEPTS_INPUT_WHILE_RUNNING

    def _track_children(self) -> None:
        """担当が起動した子を、起動の手段によらずDBの親子の対応から追う。  pyfltr: allow-comment

        turnの終わりにエンジンの処理がこの集合を見て、子を待つ途中の返答を最終結果にしない。
        結果を受け取らないまま終わった子は、二度は追わない。追うと、同じ終わりで起こし続ける。
        """
        session = self.session
        if session is None or session.terminal:
            return
        for child in agents_db.children(self.connection, self.agent_id):
            identifier = child["id"]
            if identifier not in session.live_child_session_ids and (
                agents_db.working(self.connection, child)
                or identifier not in session.observed_child_start_ids
                and agents_db.pending_reports(self.connection, [identifier])
            ):
                session.record_child_activity(identifier)

    def _busy(self, name: str) -> bool:
        return any(task.get_name() == name and not task.done() for task in self.tasks.values())

    async def _recover(self) -> None:
        """前のrunnerが途中で止まった担当を、会話の記録と照らして続ける。  pyfltr: allow-comment"""
        continuing = self.agent["state"] == "active"
        stops = [
            row for row in agents_db.open_requests(self.connection, self.agent_id) if row["kind"] in {"interrupt", "close"}
        ]
        if stops and continuing:
            # 止める依頼が残る担当は、会話を起こさずに中断で終える。  # pyfltr: allow-comment
            row = json.loads(self.agent["row"])
            row.update(status="interrupted", updated_at=agents_db.now(), finalized_at=agents_db.now())
            for request in stops:
                self.closing |= request["kind"] == "close" or bool(json.loads(request["body"]).get("stop"))
                self.answers[request["id"]] = {"status": "interrupted", "kill_requested": True}
            agents_db.finish_turn(
                self.connection,
                self.agent_id,
                turn_seq=row["turn_seq"],
                row=row,
                result=None,
                state="closed" if self.closing else "done",
                answers=self._take_answers(),
            )
            continuing = False
        for request in agents_db.open_requests(self.connection, self.agent_id):
            if request["taken_by"] is None or request["kind"] not in {"start", "send"}:
                continue
            if request["kind"] == "start":
                if self.conv_id is None or not self._recorded(request["id"]):
                    self._close({request["id"]: {"error": {"type": "RunnerFailed", "message": _LOST_START}}})
                    return
                row = json.loads(self.agent["row"])
                agents_db.answer(
                    self.connection,
                    request["id"],
                    {
                        **{key: row[key] for key in ("status", "engine", "model", "effort", "model_type", "label")},
                        "session_id": self.agent_id,
                        "root_session_id": self.agent["owner_root"],
                        "cwd": self.agent["cwd"],
                    },
                )
            elif (recorded := self._recorded(request["id"])) is None:
                raise RuntimeError(f"会話の記録を読めないため、依頼を送り直していない: {self.conv_id}")
            elif recorded:
                agents_db.answer(self.connection, request["id"], {"delivery": "reply_started", "label": ""})
            else:
                # 会話の記録に入っていない追送だけを送り直す。その入力が続きの指示も兼ねる。  # pyfltr: allow-comment
                continuing = False
        if continuing and self.conv_id is not None:
            if not self._recorded(agents_db.start_request(self.connection, self.agent_id)):
                self.fail(_LOST_START)
                return
            self._restore()
            response = await self.manager.send_message(self.conv_id, _CONTINUE)
            if self.session is None:
                raise RuntimeError(f"続きの指示を配送できない: {response.get('error') or response['delivery']}")
            self.save(force=True)

    def _recorded(self, message_id: int) -> bool | None:
        assert self.conv_id is not None
        return conversation_inputs.recorded(json.loads(self.agent["row"])["engine"], self.conv_id, message_id)

    async def run(self) -> None:
        listener = self._dirty_listener
        add_touch_listener(listener, sessions=self.manager.sessions, on_session=self._touched)
        try:
            with runtime_environment.bind(self.caller):
                await self._recover()
                while not await self._step():
                    await asyncio.sleep(POLL_SECONDS)
        finally:
            remove_touch_listener(listener)
            for task in self.tasks.values():
                task.cancel()
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)
            await self.manager.close()

    def _dirty_listener(self) -> None:
        self._dirty = True

    async def _step(self) -> bool:
        """1周の仕事を進め、担当の仕事が残っていなければ真を返す。  pyfltr: allow-comment"""
        self._accept()
        if self.conv_id is None and self.manager.sessions:
            # 起動の応答より先に会話IDを残し、直後に落ちても同じ会話を続けられるようにする。  # pyfltr: allow-comment
            self.conv_id = next(iter(self.manager.sessions))
        elif self.conv_id is not None and self.session is None and self.manager.sessions and self._busy("start"):
            self.conv_id = next(iter(self.manager.sessions))
        self._track_children()
        await self.manager._process_auto_resume(process_controls=False)
        self.save()
        if any(not task.done() for task in self.tasks.values()):
            return False
        for task in self.tasks.values():
            task.result()
        self.tasks = {key: task for key, task in self.tasks.items() if self._unanswered(key)}
        session = self.session
        if session is not None and not session.result_available:
            return False
        waiting = [row for row in agents_db.open_requests(self.connection, self.agent_id) if row["id"] not in self.answers]
        if waiting and not self.closing:
            if session is not None:
                self.finish(session)
            return False
        if session is not None:
            # 起動した側が続ける時に前のエンジンが書いていないよう、止めてから終わりを見せる。  # pyfltr: allow-comment
            await self.manager.close()
            self.finish(session)
        elif self.closing:
            self._close(self._take_answers())
        elif self.answers:
            agents_db.update(self.connection, self.agent_id, state="done", answers=self._take_answers())
        return True

    def _unanswered(self, message_id: int) -> bool:
        return agents_db.message(self.connection, message_id)["consumed_at"] is None


def run(agent_id: str, withheld: Mapping[str, str] | None = None) -> int:
    with agents_db.hold(agents_db.lock_name(agent_id)) as handle, agents_db.connect() as connection:
        if handle is None:
            return 0
        agent = agents_db.agent(connection, agent_id)
        if agent is None:
            return 0
        run_id = uuid.uuid4().hex
        runner: Runner | None = None
        try:
            # 残りが止まったと確かめるまで前の印を保ち、次のrunnerも同じ残りを調べられるようにする。  # pyfltr: allow-comment
            if residual := stop_leftovers(agent["run_id"]):
                raise RuntimeError(f"前のプロセスが止まったことを確かめられない: {'、'.join(residual)}")
            agent = agents_db.begin_run(connection, agent_id, run_id)
            if agent is None:
                return 0
            if absent := sorted(set(json.loads(agent["caller"]).get("withheld", ())).difference(withheld or {})):
                # 落ちた後の再開では、起動した側がもういないことがある。値がなくても会話を続ける。  # pyfltr: allow-comment
                _LOG.warning("withheld_environment_absent agent=%s names=%s", agent_id, ",".join(absent))
            runner = Runner(connection, agent, run_id, withheld)
            asyncio.run(runner.run())
            agents_db.end_run(connection, agent_id)
        except Exception as error:  # noqa: BLE001 -- 失敗を記録し、常駐が間隔を空けて起動し直す
            _LOG.exception("runner_failed agent=%s", agent_id)
            _record_failure(connection, agent_id, runner, error)
            return 1
        return 0


def _record_failure(connection: sqlite3.Connection, agent_id: str, runner: Runner | None, error: Exception) -> None:
    agent = agents_db.agent(connection, agent_id)
    assert agent is not None
    failures = agent["fail_count"] + 1
    if failures >= MAX_FAILURES:
        (runner or Runner(connection, agent, agent["run_id"])).fail(
            f"担当のプロセスが続けて{failures}回失敗した: {type(error).__name__}: {error}"
        )
        return
    agents_db.update(connection, agent_id, fail_count=failures, retry_at=time.time() + min(10 * 2 ** (failures - 1), 300))


def main() -> int:
    # 子のプロセスへ、まとめた形のまま渡さない。  # pyfltr: allow-comment
    withheld = json.loads(os.environ.pop(agents_db.WITHHELD_ENV, "{}"))
    logging_config.configure_logging()
    root = pathlib.Path(__file__).resolve().parents[2]
    with contextlib.ExitStack() as uses:
        with contextlib.suppress(OSError):
            # 使用中の印は、起動部分が管理する共有の環境にだけ付ける。  # pyfltr: allow-comment
            if pathlib.Path(f"{sys.prefix}.usage-lock").exists():
                uses.enter_context(environment_usage.lock(pathlib.Path(sys.prefix)))
        with contextlib.suppress(OSError), plugin_root_leases.plugin_root_lock(root.parent):
            plugin_root_leases.register_plugin_root_use(root.parent)
        return run(sys.argv[1], withheld)


if __name__ == "__main__":
    sys.exit(main())
