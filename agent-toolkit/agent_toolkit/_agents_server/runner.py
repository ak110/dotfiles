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
from collections.abc import Awaitable, Callable, Generator, Mapping
from typing import Any, override

import psutil

from agent_toolkit._agents_server import (
    admission,
    backends,
    caller_credentials,
    conversation_inputs,
    effort_control,
    logging_config,
    manager_start,
    manager_types,
    peer_sessions,
    result_contract,
    result_projection,
    runner_answers,
    service_state,
    state,
    status_rows,
    unread_sends,
    unstarted_switch,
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
    message_format,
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
HANDOVER_SECONDS = 30.0
WRITE_WAIT_SECONDS = 300.0
"""DBの書き込みの順番を待つ上限。待ち切れずに終わると、動作中のエンジンとその作業を失う。  pyfltr: allow-comment"""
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
_CONTINUE = (
    "この担当を動かすプロセスが途中で止まったため、同じ会話を続きから再開した。裏で動いていたコマンドも止まっている。\n"
    "この会話に残る操作と成果物を確かめ、済んだ操作を繰り返さずに残りを進め、所定の返却を返してください。"
)


_WITHOUT_CREDENTIALS = (
    "この会話はClaudeの認証を環境変数か`--settings`で受け取って動くが、値（{names}）が担当のプロセスに届いていない。"
    "値はDBに残さないため、起動した側から受け取れない再開では使えない。別の課金先へ替えずに止めた"
)
_WITHOUT_CREDENTIALS_NEXT = (
    "同じ値を持つセッションから`send_message`で同じ依頼を送り直す。値を持つセッションがなければ、新しい担当を起動する"
)
_LOST_START = "起動の途中で担当のプロセスが止まり、依頼が始まったかを確かめられないため、送り直していない"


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
        self.request_id: int | None = None
        """エンジンへ渡している依頼の番号。渡す本文の末尾にだけ印を付ける。  pyfltr: allow-comment"""
        self.on_started: Callable[[SessionState], None] | None = None
        self.opening = False
        """新しい会話を始めている途中か。  pyfltr: allow-comment"""
        self.unread: Callable[[SessionState], Awaitable[tuple[str, ...] | None]] | None = None

    @override
    async def _unread_followups(self, session: SessionState) -> tuple[str, ...]:
        unread = None if self.unread is None else await self.unread(session)
        return await super()._unread_followups(session) if unread is None else unread

    def _marked(self, prompt: str) -> str:
        return prompt if self.request_id is None else f"{prompt}\n{message_format.request_marker(self.request_id)}"

    @override
    async def _start_until_initialized(self, engine: str, prompt: str, *args: Any, **kwargs: Any) -> SessionState:
        return await super()._start_until_initialized(engine, self._marked(prompt), *args, **kwargs)

    @override
    async def _deliver_message(self, session_id: str, prompt: str, **kwargs: Any) -> manager_types.Delivered:
        return await super()._deliver_message(session_id, self._marked(prompt), **kwargs)

    @override
    async def _save_started_session(self, session: SessionState) -> list[dict[str, str]]:
        """レーン担当の予約を放す前に、動作中の担当としてDBへ残す。  pyfltr: allow-comment"""
        warnings = await super()._save_started_session(session)
        if self.on_started is not None:
            self.on_started(session)
        return warnings

    @override
    def _worker_ids(self, replaces: str | None) -> tuple[str, ...]:
        return (self._agent_id,)

    @override
    def _seat(self) -> str:
        return self._agent_id

    @override
    async def _claim_resume(self, resume_state: SessionResumeState) -> bool:
        return True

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
        if session.claude_api_resume_pending and (self.opening or unstarted_switch.applies(session)):
            # 作業を始める前に接続が失敗した会話は続けず、runnerが次の接続の新しい会話で始め直す。  # pyfltr: allow-comment
            return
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
        given = dict(withheld or {})
        self.absent = sorted(caller_credentials.required(caller).difference(given))
        """この実行に届いていない、Claudeの課金先を決める値の名前。  pyfltr: allow-comment"""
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
        self.opening: int | None = None
        """今の会話を始めている依頼の番号。  pyfltr: allow-comment"""
        self.conv_id: str | None = agent["conv_id"]
        self.tasks: dict[int, asyncio.Task[None]] = {}
        self.switching: asyncio.Task[None] | None = None
        """始まる前に断られた担当を、次の候補で始め直す処理。  pyfltr: allow-comment"""
        self.gone = asyncio.Event()
        self.reopening = False
        """最後に受けた追送が、終わった会話を開き直すものか。  pyfltr: allow-comment

        処理を始める前に読んだ中断も待たせるため、受けた時に決める。
        """
        self.closing = False
        self.yields = False
        """交代を取り消したか、値がなくて断ったか。残りの依頼は、正しい値で始める次のrunnerに任せる。  pyfltr: allow-comment"""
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
        profile = launch.get("startup_profile")
        document = launch.get("startup_document")
        self.opening = message_id
        try:
            with (
                self._new_conversation(message_id),
                startup_features.selection(profile),
                state.MODEL_OVERRIDE_RECORD.set(launch.get("model_override_record")),
                manager_start.CLAUDE_QUOTA_OVERRIDE.set(launch.get("claude_quota_override")),
                manager_start.PAYG_ONLY_ENGINES.set(frozenset(launch.get("payg_only_engines") or ())),
                admission.REPLY_AWAITED.set(launch.get("reply_awaited", True)),
            ):
                response = await self.manager.start(
                    launch["model_type"],
                    launch["prompt"],
                    self.agent["cwd"],
                    launch_kind=launch["mode"],
                    label=launch.get("label"),
                    excluded_candidates={
                        (engine, model, effort): reason
                        for engine, model, effort, reason in launch.get("excluded_candidates") or ()
                    },
                    startup_document=None if document is None else pathlib.Path(document),
                    startup_inputs=launch.get("startup_inputs"),
                    explicit_role_model=bool(launch.get("explicit_role_model")),
                )
        except Exception as error:  # noqa: BLE001 -- 失敗は起動した側へ返す
            _LOG.warning("runner_start_failed agent=%s error=%s", self.agent_id, type(error).__name__)
            self._close({message_id: {"error": runner_answers.error_payload(error)}})
            return
        self._opened(message_id, response, self.agent["cwd"])

    def _opened(self, message_id: int, response: Mapping[str, Any], cwd: str) -> None:
        self.conv_id = response["session_id"]
        self.save(force=True)
        agents_db.answer(
            self.connection,
            message_id,
            {**response, "session_id": self.agent_id, "root_session_id": self.agent["owner_root"], "cwd": cwd},
        )

    async def _replace(self, message_id: int, body: Mapping[str, Any]) -> None:
        """終わった会話を新しい会話へ替える。担当のIDと、起動した子との対応は変わらない。  pyfltr: allow-comment"""
        self._restore()
        previous = self.conv_id
        assert previous is not None
        if (refused := self._missing_credentials()) is not None:
            self._revert(message_id, body, self._refusal(refused))
            return
        agents_db.take(self.connection, message_id, self.run_id)
        self.opening = message_id
        try:
            options = dict(body["options"])
            with (
                self._new_conversation(message_id),
                admission.REPLY_AWAITED.set(options.pop("reply_awaited", True)),
            ):
                response = await self.manager.start_handoff(previous, **options)
        except Exception as error:  # noqa: BLE001 -- 失敗は交代を頼んだ側へ返す
            _LOG.warning("runner_replacement_failed agent=%s error=%s", self.agent_id, type(error).__name__)
            self._revert(message_id, body, runner_answers.error_payload(error))
            return
        self.manager.expired_sessions.pop(previous, None)
        self._opened(message_id, response, response["cwd"])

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

    async def _confirm_read(self, session: SessionState) -> None:
        """終わったturnへ届けた追送が読まれたかを確かめ、読まれていなければ次の実行で同じ会話を続ける。  pyfltr: allow-comment

        止めた担当と失敗で終わった担当は続けず、記録にない追送の未配送を送った側へ返す。
        """
        # 記録を書き終え、残った追送で勝手に次のturnを始めないよう、先にエンジンを止める。  # pyfltr: allow-comment
        await self.manager.close()
        continues = session.status == "completed" and not self.answers and not self.closing and not self.yields
        left = False
        for message_id, outcome in (await unread_sends.outcomes(session, self.unread)).items():
            if outcome != "read" and continues:
                left = True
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

    def _accept(self) -> None:
        requests = [row for row in agents_db.open_requests(self.connection, self.agent_id) if row["id"] not in self.tasks]
        starting = self.switching is not None or any(
            row["kind"] in agents_db.OPENINGS for row in agents_db.open_requests(self.connection, self.agent_id)
        )
        # 始め直す会話へ送ると、失敗した接続へ渡って失われる。始め直した会話が受け取るまでDBに残す。  # pyfltr: allow-comment
        held = starting or self.session is not None and self._switchable(self.session)
        for request in requests:
            body = json.loads(request["body"])
            match request["kind"]:
                case "start":
                    work = self._start(request["id"], body)
                case "replace":
                    work = self._replace(request["id"], body)
                case "send" | "effort" if self.yields or self._ends_with_unread():
                    continue
                case "effort" if not held and not self.closing and not self._busy("send") and not self._busy("effort"):
                    work = self._effort(request["id"], body)
                case "send" if any(map(self._busy, ("interrupt", "close"))):
                    # 先に次のturnを始めると、中断の返答がそのturnの終わりまで返らない。  # pyfltr: allow-comment
                    continue
                case "send" if not held and not self.closing and not self._busy("send") and not self._busy("effort"):
                    if not self._takes_input():
                        # 担当は次のturnで受け取る。DBに残すので、途中で落ちても失われない。  # pyfltr: allow-comment
                        if request["response"] is None:
                            agents_db.acknowledge(self.connection, request["id"], {"delivery": "queued"})
                        continue
                    self.reopening = self.session is None or self.session.result_available
                    work = self._send(request["id"], body)
                case "interrupt" | "close" if starting:
                    # 許可を待つ起動だけを取り消し、始まった起動は成立してから中断する。  # pyfltr: allow-comment
                    self.gone.set()
                    continue
                case "interrupt" | "close" if self.reopening and self._busy("send"):
                    # 許可を待つ再開だけを取り消す。始まった再開は、途中で止めると追送の返答を失う。  # pyfltr: allow-comment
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

    def _opening(self) -> bool:
        return any(self._busy(kind) for kind in agents_db.OPENINGS)

    def _busy(self, name: str) -> bool:
        return any(task.get_name() == name and not task.done() for task in self.tasks.values())

    async def _recover(self) -> None:
        """前のrunnerが途中で止まった担当を、会話の記録と照らして続ける。  pyfltr: allow-comment"""
        continuing = self.agent["state"] == "active"
        unread: dict[int, str] = {}  # 届いたと答えたが読まれる前に止まり、続きの指示に添える追送  # pyfltr: allow-comment
        if continuing and self._stops():
            self._stop_unresumed()
            continuing = False
        for request in agents_db.open_requests(self.connection, self.agent_id):
            if request["taken_by"] is None or request["kind"] not in {"start", "replace", "send"}:
                continue
            if request["kind"] in agents_db.OPENINGS:
                opened = agents_db.opening_request(self.connection, self.agent_id) == request["id"]
                if self.conv_id is None or not opened or not self._recorded(request["id"]):
                    lost = {"type": "RunnerFailed", "message": _LOST_START}
                    if request["kind"] == "start":
                        self._close({request["id"]: {"error": lost}})
                        return
                    self._revert(request["id"], json.loads(request["body"]), lost)
                    continuing = False
                    continue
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
                agents_db.answer(self.connection, request["id"], runner_answers.DELIVERED)
            elif json.loads(request["response"] or "{}").get("delivery") == "steered":
                unread[request["id"]] = unread_sends.marked(request)
            else:
                # 会話の記録に入っていない追送だけを送り直す。その入力が続きの指示も兼ねる。  # pyfltr: allow-comment
                continuing = False
        if (agents_db.agent(self.connection, self.agent_id) or self.agent)["state"] == "active" and (
            refused := self._missing_credentials()
        ) is not None:
            self.fail(refused.message)
            return
        if continuing and self.conv_id is not None:
            opening = agents_db.opening_request(self.connection, self.agent_id)
            if opening is not None and not self._recorded(opening):
                self.fail(_LOST_START)
                return
            self._restore()
            token = admission.CALLER_GONE.set(self.gone)
            watch = asyncio.create_task(self._watch_stops())
            try:
                response = await self.manager.send_message(
                    self.conv_id, unread_sends.attach(_CONTINUE, unread.values()), excludes_admission_wait=True
                )
            except ActionableError as error:
                if not isinstance(error.__cause__, admission.CallerGone):
                    raise
                # 次に追送を受けた時は、中断で終えた状態から続ける。  # pyfltr: allow-comment
                self.manager.expired_sessions.pop(self.conv_id, None)
                self._stop_unresumed()
                return
            finally:
                admission.CALLER_GONE.reset(token)
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
                self.gone.clear()
            if self.session is None:
                raise RuntimeError(f"続きの指示を配送できない: {response.get('error') or response['delivery']}")
            self.save(force=True)
            for message_id in unread:
                agents_db.answer(self.connection, message_id, runner_answers.DELIVERED)

    def _stops(self) -> list[sqlite3.Row]:
        return [row for row in agents_db.open_requests(self.connection, self.agent_id) if row["kind"] in agents_db.STOPS]

    async def _watch_stops(self) -> None:
        """再開の許可を待つ間に止める依頼が届いたら、待つのをやめさせる。  pyfltr: allow-comment"""
        while not self._stops():
            await asyncio.sleep(POLL_SECONDS)
        self.gone.set()

    def _stop_unresumed(self) -> None:
        """止める依頼が残る担当を、会話を起こさずに中断で終える。  pyfltr: allow-comment

        止める依頼より前の追送も同じ書き込みで確定する。残すと、止めたと返した後に会話を開き直す。
        次のturnで渡すと答えて預かった追送だけは、動いている担当の中断と同じく、破棄でなければ残して中断の後に渡す。
        """
        row = json.loads(self.agent["row"])
        row.update(status="interrupted", updated_at=agents_db.now(), finalized_at=agents_db.now())
        stops = self._stops()
        for request in stops:
            self.closing |= request["kind"] == "close" or bool(json.loads(request["body"]).get("stop"))
            self.answers[request["id"]] = {"status": "interrupted", "kill_requested": True}
        for request in agents_db.open_requests(self.connection, self.agent_id):
            if request["kind"] != "send" or request["id"] > stops[-1]["id"]:
                continue
            held = request["taken_by"] is None and json.loads(request["response"] or "{}").get("delivery") == "queued"
            if held and not self.closing:
                continue
            recorded = request["taken_by"] is not None and self._recorded(request["id"])
            if recorded is not None:
                self.answers[request["id"]] = (
                    runner_answers.DELIVERED if recorded else runner_answers.undelivered(self.agent_id, runner_answers.STOPPED)
                )
        # 受け付けた旨だけを既に返した中断（`timeout`が0）では、終わりは待機でしか届かない。  # pyfltr: allow-comment
        acknowledged = all(request["response"] is not None for request in stops)
        agents_db.finish_turn(
            self.connection,
            self.agent_id,
            turn_seq=row["turn_seq"],
            row=row,
            result=runner_answers.without_session(row) if acknowledged else None,
            state="closed" if self.closing else "done",
            answers=self._take_answers(),
        )

    def _recorded(self, message_id: int) -> bool | None:
        assert self.conv_id is not None
        return conversation_inputs.recorded(json.loads(self.agent["row"])["engine"], self.conv_id, message_id)

    async def run(self) -> None:
        admission.AGENT.set(self.agent_id)
        listener = self._dirty_listener
        add_touch_listener(listener, sessions=self.manager.sessions, on_session=self._touched)
        try:
            with runtime_environment.bind(self.caller):
                await self._recover()
                while not await self._step():
                    await asyncio.sleep(POLL_SECONDS)
        finally:
            remove_touch_listener(listener)
            tasks = self._all_tasks()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.manager.close()

    def _all_tasks(self) -> list[asyncio.Task[None]]:
        return [*self.tasks.values(), *([] if self.switching is None else [self.switching])]

    def _dirty_listener(self) -> None:
        self._dirty = True

    async def _step(self) -> bool:
        """1周の仕事を進め、担当の仕事が残っていなければ真を返す。  pyfltr: allow-comment"""
        self._accept()
        if self.session is None and self.manager.sessions and (self.conv_id is None or self._opening()):
            # 起動の応答より先に会話IDを残し、直後に落ちても同じ会話を続けられるようにする。  # pyfltr: allow-comment
            self.conv_id = next(iter(self.manager.sessions))
        self._track_children()
        await self.manager._process_auto_resume()
        self.save()
        if any(not task.done() for task in self._all_tasks()):
            return False
        for task in self._all_tasks():
            task.result()
        self.switching = None
        self.tasks = {key: task for key, task in self.tasks.items() if self._unanswered(key)}
        session = self.session
        if session is not None and self._switchable(session):
            # 空きを待つ間も中断の依頼を受け付けるよう、周回を止めずに始め直す。  # pyfltr: allow-comment
            self.switching = asyncio.create_task(self._switch(session))
            return False
        if session is not None and not session.result_available:
            return False
        if session is not None and self.unread:
            await self._confirm_read(session)
            return True
        waiting = [row for row in agents_db.open_requests(self.connection, self.agent_id) if row["id"] not in self.answers]
        if waiting and not self.closing and not self.yields:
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

    def _switchable(self, session: SessionState) -> bool:
        return not (self.closing or self.yields or self.returned_turn == session.turn_seq) and unstarted_switch.applies(session)

    async def _switch(self, session: SessionState) -> None:
        """始まる前に断られた最初のturnを、結果にせず次の候補か接続で始め直す。  pyfltr: allow-comment"""
        # 失敗した会話を作業中に数えたまま、次の会話の許可を待たない。  # pyfltr: allow-comment
        self.save(force=True)
        with self._new_conversation(self.opening):
            successor = await unstarted_switch.switch(self.manager, session)
        self.conv_id = (successor or session).session_id
        self.save(force=True)

    def _unanswered(self, message_id: int) -> bool:
        return agents_db.message(self.connection, message_id)["consumed_at"] is None


def run(agent_id: str, withheld: Mapping[str, str] | None = None) -> int:
    if withheld:
        # 終わりかけのrunnerがロックを放すまで待つ。待たずに終わると、渡された値がなくなる。  # pyfltr: allow-comment
        deadline = time.monotonic() + HANDOVER_SECONDS
        while agents_db.held(agents_db.lock_name(agent_id)) and time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)
    with agents_db.hold(agents_db.lock_name(agent_id)) as handle, agents_db.connect(wait=WRITE_WAIT_SECONDS) as connection:
        if handle is None:
            return 0
        while True:
            agent = agents_db.agent(connection, agent_id)
            if agent is None:
                return 0
            run_id = uuid.uuid4().hex
            runner: Runner | None = None
            try:
                # 残りが止まったと確かめるまで前の印を保ち、次のrunnerも調べられるようにする。  # pyfltr: allow-comment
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
            if not runner.reruns:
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
