from __future__ import annotations

import asyncio
import contextlib
import datetime
import itertools
import json
import logging
import os
import pathlib
import sqlite3
import sys
import time
import uuid
from collections.abc import Mapping

import psutil

from agent_toolkit._agents_server import (
    backends,
    conversation_inputs,
    logging_config,
    peer_sessions,
    result_projection,
    runner_answers,
    state,
    unread_sends,
    unstarted_switch,
)
from agent_toolkit._agents_server.runner_requests import RequestHandler
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._agents_server.state_publication import add_touch_listener, remove_touch_listener
from agent_toolkit._atk import launch_refresh
from agent_toolkit._common import (
    agents_db,
    agents_replies,
    environment_usage,
    inherited_venv,
    plugin_root_leases,
    process_tree,
    runtime_environment,
)

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")
POLL_SECONDS = 0.2
MAX_FAILURES = 5
HANDOVER_SECONDS = 30.0
REPLACEMENT_SECONDS = state.DEFAULT_KILL_TIMEOUT + 120.0
MAX_SWEEPS = 5
_CONTINUE = (
    "この担当を動かすプロセスが途中で止まったため、同じ会話を続きから再開した。裏で動いていたコマンドも止まっている。\n"
    "この会話に残る操作と成果物を確かめ、済んだ操作を繰り返さずに残りを進め、所定の返却を返してください。"
)
_REBOOTED = (
    "ホストが再起動した。直前に動かしていた処理が原因のおそれがある。"
    "メモリ・CPU・ディスクを使い切る処理でないと確かめるか、上限を付けるまで、その処理を実行し直さない。"
)
_LOST_START = "起動の途中で担当のプロセスが止まり、依頼が始まったかを確かめられないため、送り直していない"


def stop_leftovers(run_id: str | None) -> list[str]:
    if not run_id:
        return []
    # 列挙した後、止まる前に始まった子も止めるため、見つからなくなるまで列挙し直す。
    # 強制終了を受けてカーネル内の待ちで残るものは、列挙に残っても止まっている。
    # pyfltr: allow-comment(判断の理由)
    stopped: set[psutil.Process] = set()
    for _ in range(MAX_SWEEPS):
        if not (targets := [process for process in _marked_processes(run_id) if process not in stopped]):
            return []
        if residual := process_tree.reclaim_processes(targets, allow_kernel_wait=True):
            return [process_tree.describe(process) for process in residual]
        stopped.update(targets)
    return [process_tree.describe(process) for process in _marked_processes(run_id) if process not in stopped]


def _marked_processes(run_id: str) -> list[psutil.Process]:
    found = []
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            if process.pid != os.getpid() and process.environ().get(agents_db.RUN_ENV) == run_id:
                found.append(process)
    return found


def _ensure_stopped(run_id: str | None) -> None:
    if residual := stop_leftovers(run_id):
        raise RuntimeError(f"前のプロセスが止まったことを確かめられない: {'、'.join(residual)}")


def _rebooted(engine_start: float | None) -> bool:
    return engine_start is not None and engine_start < psutil.boot_time()


def _continuation(engine_start: float | None) -> str:
    return f"{_CONTINUE}\n{_REBOOTED}" if _rebooted(engine_start) else _CONTINUE


def _without_last(prompts: tuple[str, ...], prompt: str) -> tuple[str, ...]:
    position = next((index for index in reversed(range(len(prompts))) if prompts[index] == prompt), len(prompts))
    return prompts[:position] + prompts[position + 1 :]


class Runner(RequestHandler):
    def _accept(self) -> None:
        steered = {row["id"] for row in self._steered()}
        requests = [
            row
            for row in agents_db.open_requests(self.connection, self.agent_id)
            if row["id"] not in self.tasks and row["id"] not in steered
        ]
        # 終えた切り替えを開始中とみなすと、後の追送を止める印が残る。 pyfltr: allow-comment(判断の理由)
        switching = self.switching is not None and not self.switching.done()
        starting = switching or any(
            row["kind"] in agents_db.OPENINGS for row in agents_db.open_requests(self.connection, self.agent_id)
        )
        held = starting or self.session is not None and self._switchable(self.session)
        for request in requests:
            body = json.loads(request["body"])
            together = [request["id"]]
            match request["kind"]:
                case "start":
                    work = self._start(request["id"], body)
                case "replace" if self.switching is not None or self._busy("send"):
                    if self.switching is not None or self.reopening:
                        self.stopped.set()
                    continue
                case "replace" if self.yields:
                    continue
                case "replace":
                    late = request["id"] > self.newest_message
                    work = self._give_way(request["id"]) if late else self._replace(request["id"])
                case "send" | "effort" if self.yields or self._ends_with_unread():
                    continue
                case "effort" if not held and not self.closing and not self._busy("send") and not self._busy("effort"):
                    work = self._effort(request["id"], body)
                case "send" if steered and self._takes_input() or any(map(self._busy, ("interrupt", "close"))):
                    continue
                case "send" if not held and not self.closing and not self._busy("send") and not self._busy("effort"):
                    if (reason := self._unavailable()) is not None:
                        self.answers[request["id"]] = runner_answers.unavailable(self.agent_id, reason)
                        continue
                    if not self._takes_input():
                        if request["response"] is None:
                            agents_db.acknowledge(self.connection, request["id"], {"delivery": "queued"})
                        continue
                    self.reopening = self.session is None or self.session.result_available
                    batch = self._batch(requests[requests.index(request) :])
                    together = [row["id"] for row in batch]
                    work = self._send(batch, continues=self._continues_turn())
                case "interrupt" | "close" if starting:
                    # まだ会話を開いていない起動だけを取り消し、始まった起動は成立してから中断する。
                    # pyfltr: allow-comment(判断の理由)
                    self.stopped.set()
                    continue
                case "interrupt" | "close" if self.reopening and self._busy("send"):
                    # まだ開いていない再開だけを取り消す。始まった再開は、止めると追送の返答を失う。
                    # pyfltr: allow-comment(判断の理由)
                    self.stopped.set()
                    continue
                case "interrupt" | "close":
                    work = self._interrupt(request["id"], body, close=request["kind"] == "close" or bool(body.get("stop")))
                case _:
                    continue
            task = asyncio.create_task(work, name=request["kind"])
            self.tasks.update(dict.fromkeys(together, task))

    def _batch(self, requests: list[sqlite3.Row]) -> list[sqlite3.Row]:
        """実行中に入力を足せないエンジンでは、続けて待つ追送を1つのターンへまとめる。
        1件ずつ渡すと、後の指示が前の指示のターンの終わりまで届かない。 pyfltr: allow-comment(判断の理由)
        """
        if self._accepts_while_running():
            return requests[:1]
        renews = [bool(json.loads(row["body"]).get("new_assignment")) if row["kind"] == "send" else None for row in requests]
        return [row for row, _ in itertools.takewhile(lambda pair: pair[1] == renews[0], zip(requests, renews, strict=True))]

    def _accepts_while_running(self) -> bool:
        session = self.session
        engine = json.loads(self.agent["row"])["engine"] if session is None else session.engine
        backend = backends.backend_class(engine)
        return backend is not None and backend.ACCEPTS_INPUT_WHILE_RUNNING

    def _continues_turn(self) -> bool:
        session = self.session
        return (
            session is not None
            and session.status in {"completed", "failed"}
            and not self._accepts_while_running()
            and self._unavailable() is None
        )

    def _unavailable(self) -> str | None:
        """利用枠の上限などで終わった会話へ溜まった追送を続けて渡すと、同じ失敗を繰り返し、交代が遅れる。
        終えた後に届いた追送は、枠が戻った後のこともあるため、次のランナーがそのまま渡す。 pyfltr: allow-comment(判断の理由)
        """
        session = self.session
        if session is None or not session.result_available or session.status != "failed":
            return None
        return self.manager._unavailable_reason(session)

    def _takes_input(self) -> bool:
        session = self.session
        return session is None or session.terminal or session.awaiting_auto_resume or self._accepts_while_running()

    def _steered(self) -> list[sqlite3.Row]:
        """`agents_db.steer`が実行中のターンへ渡した追送。 pyfltr: allow-comment(連動先)"""
        found = [
            row
            for row in agents_db.steered(self.connection, self.agent_id, self.run_id)
            if row["id"] not in self.tasks.keys() | self.answers.keys() | self.unread
        ]
        return [] if found and self._accepts_while_running() else found

    async def _settle_steered(self) -> None:
        """渡しただけの追送は、担当が読む前にターンが終わると失われるため、読んだと確かめてから済みにする。
        pyfltr: allow-comment(判断の理由)
        """
        if not (given := self._steered()):
            return
        session = self.session
        for request in given:
            if session is not None and request["id"] not in self.steered:
                self.steered.add(request["id"])
                await self._record_later(session, [request], json.loads(request["response"]))
        if not self._takes_input() or self._busy("interrupt") or self._busy("close"):
            return
        engine = json.loads(self.agent["row"])["engine"] if session is None else session.engine
        for request in given:
            message_id, body = request["id"], json.loads(request["body"])
            answer = json.loads(request["response"])
            self.steered.discard(message_id)
            if await asyncio.to_thread(conversation_inputs.read, engine, self.conv_id or "", message_id) is not False:
                agents_db.answer(self.connection, message_id, answer)
                continue
            if session is not None:
                session.followup_prompts = _without_last(session.followup_prompts, body["prompt"])
            if self.closing:
                agents_db.answer(self.connection, message_id, runner_answers.undelivered(self.agent_id, runner_answers.STOPPED))
            else:
                agents_db.hold_again(self.connection, message_id)

    async def _recover(self) -> None:
        continuing = self.agent["state"] == "active"
        unread: dict[int, str] = {}
        if continuing and self._stops():
            self._stop_unresumed()
            continuing = False
        elif continuing and self._replacing():
            self._end_unresumed(reports=True)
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
                raise RuntimeError(f"セッション記録を読めないため、依頼を送り直していない: {self.conv_id}")
            elif recorded:
                agents_db.answer(self.connection, request["id"], runner_answers.DELIVERED)
            elif json.loads(request["response"] or "{}").get("delivery") == "steered":
                unread[request["id"]] = unread_sends.marked(request)
            else:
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
            response = await self.manager.send_message(
                self.conv_id, unread_sends.attach(_continuation(self.agent["engine_start"]), unread.values())
            )
            if self.session is None:
                raise RuntimeError(f"続きの指示を配送できない: {response.get('error') or response['delivery']}")
            self.save(force=True)
            for message_id in unread:
                request = agents_db.message(self.connection, message_id)
                accepted = agents_replies.delivery_mark(request, response) == "accepted"
                agents_db.answer(self.connection, message_id, runner_answers.DELIVERED if accepted else response)

    def _stops(self) -> list[sqlite3.Row]:
        return [row for row in agents_db.open_requests(self.connection, self.agent_id) if row["kind"] in agents_db.STOPS]

    def _replacing(self) -> bool:
        return any(
            row["kind"] == "replace" and row["taken_by"] is None
            for row in agents_db.open_requests(self.connection, self.agent_id)
        )

    def _stop_unresumed(self) -> None:
        """止める依頼より前の追送も同じ書き込みで確定する。
        残すと、止めたと返した後に会話を開き直す。 pyfltr: allow-comment(判断の理由)
        """
        stops = self._stops()
        for request in stops:
            self.closing |= request["kind"] == "close" or bool(json.loads(request["body"]).get("stop"))
            self.answers[request["id"]] = {"status": "interrupted", "kill_requested": True}
        for request in agents_db.open_requests(self.connection, self.agent_id):
            if request["kind"] == "replace" and request["taken_by"] is None:
                agents_db.answer(self.connection, request["id"], {"error": runner_answers.REPLACEMENT_STOPPED})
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
        self._end_unresumed(reports=all(request["response"] is not None for request in stops))

    def _end_unresumed(self, *, reports: bool) -> None:
        row = json.loads(self.agent["row"])
        row.update(status="interrupted", updated_at=agents_db.now(), finalized_at=agents_db.now())
        agents_db.finish_turn(
            self.connection,
            self.agent_id,
            turn_seq=row["turn_seq"],
            row=row,
            result=runner_answers.without_session(row) if reports else None,
            state="closed" if self.closing else "done",
            answers=self._take_answers(),
        )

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
            tasks = self._all_tasks()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._stop_engine()

    async def _stop_engine(self) -> bool:
        try:
            await self.manager.close()
        except Exception:  # noqa: BLE001 -- 失敗の種類によらず、残ったプロセスで判定する
            _LOG.warning("runner_close_failed agent=%s stopped=%s", self.agent_id, self.engine_stopped, exc_info=True)
            if not self.engine_stopped:
                await asyncio.to_thread(_ensure_stopped, self.run_id)
            self.engine_stopped = True
            return False
        self.engine_stopped = True
        return True

    def _all_tasks(self) -> list[asyncio.Task[None]]:
        return [*self.tasks.values(), *([] if self.switching is None else [self.switching])]

    def _dirty_listener(self) -> None:
        self._dirty = True

    async def _step(self) -> bool:
        await self._settle_steered()
        self._accept()
        if self.session is None and self.manager.sessions and (self.conv_id is None or self._opening()):
            self.conv_id = next(iter(self.manager.sessions))
        self._track_children()
        if not (self._takes_input() and self._steered()):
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
            # 始め直す間も中断の依頼を受け付けるよう、周回を止めずに始め直す。 pyfltr: allow-comment(判断の理由)
            self.switching = asyncio.create_task(self._switch(session))
            return False
        if session is not None and not session.result_available:
            return False
        if session is not None and self.unread:
            # 記録を書き終え、残った追送で勝手に次のターンを始めないよう、先にエンジンを止める。
            # pyfltr: allow-comment(判断の理由)
            before = await unread_sends.outcomes(session, self.unread)
            stopped_itself = await self._stop_engine()
            # 停止が長引く間に始まった次のターンは途中で止めたので、その応答を読んだ証拠にしない。
            # pyfltr: allow-comment(判断の理由)
            await self._confirm_read(session, None if stopped_itself else before)
            return True
        if self._steered():
            return False
        waiting = [row for row in agents_db.open_requests(self.connection, self.agent_id) if row["id"] not in self.answers]
        if waiting and not self.closing and not self.yields:
            if self._continues_turn():
                if self.answers:
                    agents_db.update(self.connection, self.agent_id, state="active", answers=self._take_answers())
            elif session is not None:
                self.finish(session)
            return False
        if session is not None:
            await self._stop_engine()
            self.finish(session)
        elif self.closing:
            self._close(self._take_answers())
        elif self.answers:
            self._finish_without_session()
        return True

    def _finish_without_session(self) -> None:
        agent = agents_db.agent(self.connection, self.agent_id) or self.agent
        resume = peer_sessions.decode_resume(agent) if self.agent["state"] == "active" else None
        if resume is not None and resume.status in {"completed", "failed"} and not self._accepts_while_running():
            payload = {**state.terminal_result_payload(resume), "label": resume.label}
            if not result_projection.is_finalized_wait_statement(payload):
                agents_db.finish_turn(
                    self.connection,
                    self.agent_id,
                    turn_seq=resume.turn_seq,
                    row=json.loads(agent["row"]),
                    result=payload,
                    answers=self._take_answers(),
                )
                return
        agents_db.update(self.connection, self.agent_id, state="done", answers=self._take_answers())

    def _switchable(self, session: SessionState) -> bool:
        return not (self.closing or self.yields or self.returned_turn == session.turn_seq) and unstarted_switch.applies(session)

    async def _switch(self, session: SessionState) -> None:
        self.save(force=True)
        with self._new_conversation(self.opening):
            successor = await unstarted_switch.switch(self.manager, session)
        self.conv_id = (successor or session).session_id
        self.save(force=True)

    def _unanswered(self, message_id: int) -> bool:
        return agents_db.message(self.connection, message_id)["consumed_at"] is None


def _await_previous(agent_id: str) -> None:
    started = time.monotonic()
    with agents_db.connect() as connection:
        while agents_db.held(agents_db.lock_name(agent_id)):
            requests = agents_db.open_requests(connection, agent_id)
            replacing = any(row["kind"] == "replace" and row["taken_by"] is None for row in requests)
            if time.monotonic() - started >= (REPLACEMENT_SECONDS if replacing else HANDOVER_SECONDS):
                return
            time.sleep(POLL_SECONDS)


def _crashed(agent: sqlite3.Row) -> bool:
    # 例外で失敗を記録した実行にも、残ったプロセスを止めるための印がある。 pyfltr: allow-comment(判断の理由)
    if agent["run_id"] is None or agent["retry_at"] is not None:
        return False
    return not _rebooted(agent["engine_start"] or datetime.datetime.fromisoformat(agent["updated_at"]).timestamp())


def _retry_pending(agent: sqlite3.Row) -> bool:
    return agent["fail_count"] > 0 and agent["retry_at"] is not None and agent["retry_at"] > time.time()


def _retry_at(failures: int) -> float:
    return time.time() + min(10 * 2 ** (failures - 1), 300)


def run(agent_id: str, withheld: Mapping[str, str] | None = None) -> int:
    if withheld:
        _await_previous(agent_id)
    with agents_db.hold(agents_db.lock_name(agent_id)) as handle, agents_db.connect() as connection:
        if handle is None:
            return 0
        reruns = False
        while True:
            agent = agents_db.agent(connection, agent_id)
            if agent is None:
                return 0
            # 常駐の交代で先に起動していた別のランナーも、ロックを取ってから期限を確かめる。 pyfltr: allow-comment(判断の理由)
            if _retry_pending(agent) and not any(
                row["kind"] in agents_db.STOPS or row["kind"] == "replace" and row["taken_by"] is None
                for row in agents_db.open_requests(connection, agent_id)
            ):
                return 0
            run_id = f"{agents_db.STEERED_RUN}{uuid.uuid4().hex}"
            runner: Runner | None = None
            try:
                # 残りが止まったと確かめるまで前の印を保ち、次のランナーも調べられるようにする。
                # pyfltr: allow-comment(判断の理由)
                _ensure_stopped(agent["run_id"])
                failures = agent["fail_count"] + 1 if _crashed(agent) else 0
                retry_at = _retry_at(failures) if 0 < failures < MAX_FAILURES else None
                agent = agents_db.begin_run(connection, agent_id, run_id, reruns=reruns, crash_retry_at=retry_at)
                if agent is None:
                    return 0
                runner = Runner(connection, agent, run_id, withheld)
                if failures >= MAX_FAILURES and not runner._stops() and not runner._replacing():
                    runner.fail(f"担当のプロセスが続けて{failures}回失敗した: 強制終了で後始末をせずに停止した")
                else:
                    asyncio.run(runner.run())
                agents_db.end_run(connection, agent_id)
            except Exception as error:  # noqa: BLE001 -- 失敗を記録し、常駐が間隔を空けて起動し直す
                _LOG.exception("runner_failed agent=%s", agent_id)
                _record_failure(connection, agent_id, runner, error)
                return 1
            reruns = runner.reruns
            if not reruns:
                return 0


def _record_failure(connection: sqlite3.Connection, agent_id: str, runner: Runner | None, error: Exception) -> None:
    agent = agents_db.agent(connection, agent_id)
    assert agent is not None
    if agents_db.has_work(connection, agent):
        failures = agent["fail_count"] + 1
        if failures < MAX_FAILURES:
            agents_db.update(connection, agent_id, fail_count=failures, retry_at=_retry_at(failures))
            return
        (runner or Runner(connection, agent, agent["run_id"])).fail(
            f"担当のプロセスが続けて{failures}回失敗した: {type(error).__name__}: {error}"
        )
    if (runner is not None and runner.engine_stopped) or not stop_leftovers(agent["run_id"]):
        agents_db.end_run(connection, agent_id)
    else:
        # 残りを止める印をクラッシュと区別し、追送・交代が書いた直接起動の猶予は保つ。 pyfltr: allow-comment(判断の理由)
        with agents_db.transaction(connection):
            connection.execute("UPDATE agents SET retry_at=? WHERE id=? AND retry_at IS NULL", (time.time(), agent_id))


def main() -> int:
    withheld = json.loads(os.environ.pop(agents_db.WITHHELD_ENV, "{}"))
    # Claudeを起動する部品は渡した環境をこの環境に重ねるため、残すと担当のシェルへ届く。 pyfltr: allow-comment(外部制約)
    inherited_venv.strip_distribution_pythonpath(os.environ)
    logging_config.configure_logging()
    root = pathlib.Path(__file__).resolve().parents[2]
    with contextlib.ExitStack() as uses:
        with contextlib.suppress(OSError):
            if pathlib.Path(f"{sys.prefix}.usage-lock").exists():
                uses.enter_context(environment_usage.lock(pathlib.Path(sys.prefix)))
        with contextlib.suppress(OSError), plugin_root_leases.plugin_root_lock(root.parent):
            plugin_root_leases.register_plugin_root_use(root.parent)
        uses.enter_context(launch_refresh.waiting("background"))
        return run(sys.argv[1], withheld)


if __name__ == "__main__":
    sys.exit(main())
