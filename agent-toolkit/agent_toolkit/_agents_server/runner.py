"""担当1人を最後まで動かすプロセス。  pyfltr: allow-comment

1回の起動で担当1人のエンジンを持ち、依頼（起動・追送・中断・破棄）をDBから受け取り、結果をDBへ確定して終わる。
管理サービスとは状態も接続も共有しないため、配布物の更新と管理サービスの交代は動作中の担当に影響しない。
裏のコマンド、子の担当、利用上限の解除を待つ間も同じプロセスが残り、待ちが済むと同じ会話を続ける。
落ちた時は、次のrunnerが同じ会話を続きから始める。元の依頼は送り直さない。
"""

from __future__ import annotations

import asyncio
import contextlib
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
    admission,
    backends,
    logging_config,
    runner_answers,
    state,
    unread_sends,
    unstarted_switch,
)
from agent_toolkit._agents_server.runner_requests import RequestHandler
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._agents_server.state_publication import add_touch_listener, remove_touch_listener
from agent_toolkit._common import (
    agents_db,
    environment_usage,
    plugin_root_leases,
    process_tree,
    runtime_environment,
)
from agent_toolkit._common.next_action import ActionableError

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")
POLL_SECONDS = 0.2
MAX_FAILURES = 5
HANDOVER_SECONDS = 30.0
REPLACEMENT_SECONDS = state.DEFAULT_KILL_TIMEOUT + 120.0
MAX_SWEEPS = 5
WRITE_WAIT_SECONDS = 300.0
"""DBの書き込みの順番を待つ上限。待ち切れずに終わると、動作中のエンジンとその作業を失う。  pyfltr: allow-comment"""
_CONTINUE = (
    "この担当を動かすプロセスが途中で止まったため、同じ会話を続きから再開した。裏で動いていたコマンドも止まっている。\n"
    "この会話に残る操作と成果物を確かめ、済んだ操作を繰り返さずに残りを進め、所定の返却を返してください。"
)
_LOST_START = "起動の途中で担当のプロセスが止まり、依頼が始まったかを確かめられないため、送り直していない"


def stop_leftovers(run_id: str | None) -> list[str]:
    """前のrunnerの印を持つプロセスを止め、残ったものの説明を返す。  pyfltr: allow-comment

    残りが止まったと確かめる前に続きを始めると、同じ作業ツリーへ2つの会話が書く。
    """
    if not run_id:
        return []
    # 列挙した後、止まる前に始まった子も止めるため、見つからなくなるまで列挙し直す。  # pyfltr: allow-comment
    for _ in range(MAX_SWEEPS):
        if not (targets := _marked_processes(run_id)):
            return []
        if residual := process_tree.reclaim_processes(targets):
            return [process_tree.describe(process) for process in residual]
    return [process_tree.describe(process) for process in _marked_processes(run_id)]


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


class Runner(RequestHandler):
    """依頼を受け取り、落ちた担当を続け、仕事がなくなるまで周回する。  pyfltr: allow-comment"""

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
                case "replace" if self.switching is not None or self._busy("send"):
                    # 許可を待つ会話だけを取り消し、動き始めた会話は、その依頼を渡し終えてから止める。  # pyfltr: allow-comment
                    if self.switching is not None or self.reopening:
                        self.gone.set()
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

    async def _recover(self) -> None:
        """前のrunnerが途中で止まった担当を、会話の記録と照らして続ける。  pyfltr: allow-comment"""
        continuing = self.agent["state"] == "active"
        unread: dict[int, str] = {}  # 届いたと答えたが読まれる前に止まり、続きの指示に添える追送  # pyfltr: allow-comment
        if continuing and self._stops():
            self._stop_unresumed()
            continuing = False
        elif continuing and self._replacing():
            # 前の会話は、続きを始めても交代で止まる。  # pyfltr: allow-comment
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

    def _replacing(self) -> bool:
        """動作中に頼まれ、まだ始めていない交代が残るか。  pyfltr: allow-comment"""
        return any(
            row["kind"] == "replace" and row["taken_by"] is None
            for row in agents_db.open_requests(self.connection, self.agent_id)
        )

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
        self._end_unresumed(reports=all(request["response"] is not None for request in stops))

    def _end_unresumed(self, *, reports: bool) -> None:
        """落ちた時に動作中だった会話を、起こさずに中断で終える。  pyfltr: allow-comment"""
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
            await self._stop_engine()

    async def _stop_engine(self) -> bool:
        """エンジンを止め、自分で終わったかを返す。  pyfltr: allow-comment

        停止が失敗しても、この実行のプロセスが残らなければ止まったものとする。
        例外で終わると、終わったturnの結果が記録されず、次のrunnerが同じ会話のturnをもう1回動かす。
        """
        try:
            await self.manager.close()
        except Exception:  # noqa: BLE001 -- 失敗の種類によらず、残ったプロセスで判定する
            _LOG.warning("runner_close_failed agent=%s stopped=%s", self.agent_id, self.stopped, exc_info=True)
            if not self.stopped:
                await asyncio.to_thread(_ensure_stopped, self.run_id)
            self.stopped = True
            return False
        self.stopped = True
        return True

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
            # 記録を書き終え、残った追送で勝手に次のturnを始めないよう、先にエンジンを止める。  # pyfltr: allow-comment
            before = await unread_sends.outcomes(session, self.unread)
            stopped_itself = await self._stop_engine()
            # 停止が長引く間に始まった次のturnは途中で止めたので、その応答を読んだ証拠にしない。  # pyfltr: allow-comment
            await self._confirm_read(session, None if stopped_itself else before)
            return True
        waiting = [row for row in agents_db.open_requests(self.connection, self.agent_id) if row["id"] not in self.answers]
        if waiting and not self.closing and not self.yields:
            if session is not None:
                self.finish(session)
            return False
        if session is not None:
            # 起動した側が続ける時に前のエンジンが書いていないよう、止めてから終わりを見せる。  # pyfltr: allow-comment
            await self._stop_engine()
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


def _await_previous(agent_id: str) -> None:
    """前のrunnerがロックを放すまで待つ。待たずに終わると、渡された値がなくなる。

    交代では、前のrunnerが渡す途中の追送とturnの停止を終えるまで放さないため、長く待つ。  pyfltr: allow-comment
    """
    started = time.monotonic()
    with agents_db.connect() as connection:
        while agents_db.held(agents_db.lock_name(agent_id)):
            requests = agents_db.open_requests(connection, agent_id)
            replacing = any(row["kind"] == "replace" and row["taken_by"] is None for row in requests)
            if time.monotonic() - started >= (REPLACEMENT_SECONDS if replacing else HANDOVER_SECONDS):
                return
            time.sleep(POLL_SECONDS)


def run(agent_id: str, withheld: Mapping[str, str] | None = None) -> int:
    if withheld:
        _await_previous(agent_id)
    with agents_db.hold(agents_db.lock_name(agent_id)) as handle, agents_db.connect(wait=WRITE_WAIT_SECONDS) as connection:
        if handle is None:
            return 0
        reruns = False
        while True:
            agent = agents_db.agent(connection, agent_id)
            if agent is None:
                return 0
            run_id = f"{agents_db.FRESH_RUN}{uuid.uuid4().hex}"
            runner: Runner | None = None
            try:
                # 残りが止まったと確かめるまで前の印を保ち、次のrunnerも調べられるようにする。  # pyfltr: allow-comment
                _ensure_stopped(agent["run_id"])
                agent = agents_db.begin_run(connection, agent_id, run_id, reruns=reruns)
                if agent is None:
                    return 0
                runner = Runner(connection, agent, run_id, withheld)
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
