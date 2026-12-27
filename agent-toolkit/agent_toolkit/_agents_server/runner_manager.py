from __future__ import annotations

import contextlib
import datetime
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any, override

from agent_toolkit._agents_server import (
    agents_wait,
    manager_types,
    result_contract,
    resume_waits,
    runner_wait,
    shared_layout,
    unstarted_switch,
    wait_output,
    wait_summary,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.resume_waits import has_pending_auto_resume_targets
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._common import (
    agents_db,
    message_format,
)

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")
_ABSENT_VALUES = (
    "起動した側が渡した次の環境変数は、この担当のプロセスに届いていない: {names}\n"
    "その値が要る操作は実行せず、値を持つ会話からの追送が要ることを、変数名と一緒に結果へ書いて返す。ほかの作業は続ける。"
)


class RunnerManager(AgentsServerManager):
    def __init__(self, agent: sqlite3.Row, connection: sqlite3.Connection) -> None:
        super().__init__(
            launcher=agent["launcher"], root_session_id=agent["owner_root"], log_directory=agents_db.event_log_directory()
        )
        self._agent_id = agent["id"]
        self._connection = connection
        self.request_id: int | None = None
        self.on_started: Callable[[SessionState], None] | None = None
        self.absent: tuple[str, ...] = ()
        """起動した側が渡し、この実行に届いていない環境変数の名前。

        この実行が渡す本文には毎回添える。1回で済ませると、届かなかった追送や候補を替えた始め直しの後に、
        作業する担当へ伝わらない。 pyfltr: allow-comment(判断の理由)
        """
        self._absent_logged = False
        self.opening = False
        self.unread: Callable[[SessionState], Awaitable[tuple[str, ...] | None]] | None = None

    @override
    async def _unread_followups(self, session: SessionState) -> tuple[str, ...]:
        unread = None if self.unread is None else await self.unread(session)
        return await super()._unread_followups(session) if unread is None else unread

    def _with_absent(self, prompt: str) -> str:
        if not self.absent:
            return prompt
        if not self._absent_logged:
            self._absent_logged = True
            _LOG.info("withheld_environment_absent agent=%s names=%s", self._agent_id, ",".join(self.absent))
        return f"{prompt}\n\n{_ABSENT_VALUES.format(names='、'.join(self.absent))}"

    def _marked(self, prompt: str) -> str:
        return prompt if self.request_id is None else f"{prompt}\n{message_format.request_marker(self.request_id)}"

    @override
    async def _start_until_initialized(self, engine: str, prompt: str, *args: Any, **kwargs: Any) -> SessionState:
        return await super()._start_until_initialized(engine, self._marked(self._with_absent(prompt)), *args, **kwargs)

    @override
    async def _deliver_message(self, session_id: str, prompt: str, **kwargs: Any) -> manager_types.Delivered:
        return await super()._deliver_message(session_id, self._marked(self._with_absent(prompt)), **kwargs)

    @override
    async def _save_started_session(self, session: SessionState) -> list[dict[str, str]]:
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
    async def _advance_pending_result(self, session: SessionState) -> None:
        if session.claude_api_resume_pending and (self.opening or unstarted_switch.applies(session)):
            return
        collected = False
        silent = []
        waits = resume_waits.is_background_completion_wait(session)
        for child in [key for key in session.live_child_session_ids if waits and agents_db.is_agent_id(key)]:
            with agents_db.snapshot(self._connection):
                row = agents_db.agent(self._connection, child)
                working = row is not None and agents_db.working(self._connection, row)
                reported = bool(agents_db.pending_reports(self._connection, [child]))
            if working:
                continue
            session.live_child_session_ids.discard(child)
            if reported:
                session.record_child_completion(child)
            else:
                session.discard_child_completions((child,))
                collected = True
                if row is not None and json.loads(row["row"])["status"] == "interrupted":
                    silent.append(child)
        pending = session.pending_result
        if collected and pending is not None:
            message = pending.get("agent_message")
            waiting = result_contract.is_session_wait_statement(session, message)
            others = has_pending_auto_resume_targets(session) or bool(session.terminal_child_session_ids)
            if not others and not waiting:
                self._publish_pending_result(session)
                return
            # ほかの会話が中断した子は結果を残さない。待つ担当へ伝え終えるまで、終わった子として追跡に残す。
            # 担当が自分で止めた子を、残りの子を待つ間に知らせないよう、待つ相手に挙げた子に限る。
            # pyfltr: allow-comment(判断の理由)
            target = result_contract.wait_statement_target(message) or ""
            for child in silent:
                if waiting and (not others or child in target):
                    session.record_child_completion(child)
        await super()._advance_pending_result(session)

    @override
    def _children_to_deliver(self, session: SessionState) -> set[str]:
        if any(task.waits_for_children for task in session.live_tasks.values()) or resume_waits.cli_turn_may_continue(session):
            return set()
        overdue = datetime.datetime.now().astimezone() - datetime.timedelta(seconds=resume_waits.CHILD_RESULT_GRACE_SECONDS)
        early = set()
        for child in session.live_child_session_ids | session.terminal_child_session_ids:
            reports = agents_db.pending_reports(self._connection, [child])
            ended = [report["created_at"] for report in reports]
            if child in session.terminal_child_session_ids and not reports:
                row = agents_db.agent(self._connection, child)
                ended = [] if row is None else [row["updated_at"]]
            if any(report["kind"] == "notice" for report in reports) or (
                child in session.terminal_child_session_ids
                and any(datetime.datetime.fromisoformat(moment) <= overdue for moment in ended)
            ):
                early.add(child)
        return early

    @override
    async def _resume_children(
        self, session: SessionState, identifiers: list[str], unobserved: set[str], early: set[str]
    ) -> None:
        children = sorted(
            child
            for child in early.union(identifiers)
            if agents_db.is_agent_id(child) and shared_layout.valid_session_id(child)
        )
        if not children:
            await super()._resume_children(session, identifiers, unobserved, early)
            return
        assert self._root_session_id is not None
        pending = session.pending_result
        with contextlib.ExitStack() as locks, contextlib.ExitStack() as files:
            route = agents_wait.resume_route(self._root_session_id, session.session_id, files)

            def prepare() -> tuple[runner_wait.Batch | None, str]:
                if not all(runner_wait.reserve(locks, child) for child in children):
                    return None, ""
                with agents_db.connect() as connection:
                    batch = runner_wait.prepare(connection, children, route.runner_result_row, parent=self._agent_id)
                if batch is None:
                    return None, "結果の本文を保存できませんでした。未回収の結果は`atk agents wait`で受け取ってください。"
                rows = [wait_output.public_wait_response(row) for row in batch.rows]
                reference, _ = wait_summary.prepare_notices_reference(
                    rows, lambda body: route.body_writer.write("notices", body)
                )
                summary = wait_summary.render(rows, notices_reference=reference, for_resume=True)
                other = sorted(set(identifiers).difference(row["session_id"] for row in rows))
                if silent := [child for child in other if agents_db.is_agent_id(child)]:
                    summary += f"渡す結果のない終わった子（中断されたか、結果を受け取り済み）: {', '.join(silent)}\n"
                if summary and (threads := [child for child in other if child not in silent]):
                    summary += f"別に結果を確認するセッション・スレッド: {', '.join(threads)}\n"
                return batch, summary

            batch, summary = await run_file_operation(prepare)
            if session.pending_result is not pending or session.interrupt_requested:
                return
            if batch is None:
                if summary:
                    await self._deliver_child_results(session, identifiers, unobserved, summary)
                return
            # 通知を見つけてから本文を読むまでに子が終わったら、次の巡回で終了も反映してから送る。
            # pyfltr: allow-comment(判断の理由)
            for child in early.difference(identifiers):
                row = agents_db.agent(self._connection, child)
                if row is not None and not agents_db.working(self._connection, row):
                    return
            if not summary and not identifiers:
                return
            if await self._deliver_child_results(session, identifiers, unobserved, summary):
                files.pop_all()
                if batch.consumed:
                    agents_db.consume(self._connection, batch.consumed)
                    await run_file_operation(route.record_runner_rows, batch.items())
