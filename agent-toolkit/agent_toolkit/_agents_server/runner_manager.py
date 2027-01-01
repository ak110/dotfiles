from __future__ import annotations

import contextlib
import dataclasses
import datetime
import functools
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any, override

from agent_toolkit._agents_server import (
    agents_wait,
    codex,
    manager_types,
    result_contract,
    resume_waits,
    runner_wait,
    shared_layout,
    turn_state,
    unread_sends,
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


@dataclasses.dataclass(frozen=True)
class _Sent:
    turn_seq: int
    reports: frozenset[int]
    marks: frozenset[str]


class RunnerManager(AgentsServerManager):
    # まとめて届ける後続の依頼にも一覧が要るため、runner_clientが保存前に各依頼へ添える。 pyfltr: allow-comment(判断の理由)
    _include_review_list = False

    def __init__(self, agent: sqlite3.Row, connection: sqlite3.Connection) -> None:
        super().__init__(
            launcher=agent["launcher"], root_session_id=agent["owner_root"], log_directory=agents_db.event_log_directory()
        )
        self._agent_id = agent["id"]
        self._connection = connection
        self.request_id: int | None = None
        self.batched: tuple[str, ...] = ()
        self.on_started: Callable[[SessionState], None] | None = None
        self.absent: tuple[str, ...] = ()
        """起動した側が渡し、この実行に届いていない環境変数の名前。

        この実行が渡す本文には毎回添える。1回で済ませると、届かなかった追送や候補を替えた始め直しの後に、
        作業する担当へ伝わらない。 pyfltr: allow-comment(判断の理由)
        """
        self._absent_logged = False
        self._sent: _Sent | None = None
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
        if self.request_id is None:
            return prompt
        return unread_sends.join(f"{prompt}\n{message_format.request_marker(self.request_id)}", self.batched)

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
        if resume_waits.is_background_completion_wait(session):
            self.track_children(session)
            if self._nothing_awaited(session):
                backend = self._backends.get(session.engine)
                if not isinstance(backend, codex.AppServerManager) or not await backend.retry_held_limit(session):
                    self._publish_pending_result(session)
                return
        await super()._advance_pending_result(session)

    def track_children(self, session: SessionState) -> None:
        session.child_reader = functools.partial(self._read_children, session)
        session.read_children()

    def _read_children(self, session: SessionState, message: object) -> agents_db.Children:
        """結果のない終わりは、担当が待つ相手に挙げた子に限って数え、自分で止めた子では起こさない。
        ほかに待つものがなければ、このターンの間に終わった子も数え、担当が待ち続けないようにする。
        子の結果を渡して始めたターンは受領の印より先に終わりうるため、渡したものを印を待たずに除く。
        残すと、そのターンの過負荷や利用上限の失敗を子を待つ保留にし、解除を待つ自動再開をしない。
        送信が排他を待つ間に別の追送がターンを始めうるため、自動再開が始めたターンに限る。
        pyfltr: allow-comment(判断の理由)
        """
        sent = (
            self._sent
            if self._sent is not None and self._sent.turn_seq != session.turn_seq == session.auto_resumed_turn
            else None
        )
        with agents_db.snapshot(self._connection):
            found = agents_db.child_view(self._connection, self._agent_id, sent=() if sent is None else sent.reports)
        if sent is not None:
            found = dataclasses.replace(
                found, silent={child: mark for child, mark in found.silent.items() if mark not in sent.marks}
            )
        if not found.silent:
            return found
        if not result_contract.is_session_wait_statement(session, message):
            return dataclasses.replace(found, silent={})
        targets = " ".join(result_contract.wait_statement_targets(message))
        others = found.working or found.reported or session.live_tasks or session.codex_live_subagent_thread_ids
        only_children = not others and (not isinstance(session.hold, turn_state.BackgroundWait) or session.hold.children_only)
        begun = datetime.datetime.fromisoformat(session.started_at)
        return dataclasses.replace(
            found,
            silent={
                child: mark
                for child, mark in found.silent.items()
                if child in targets
                or child in found.reported
                or only_children
                and datetime.datetime.fromisoformat(found.since[child]) >= begun
            },
        )

    def _nothing_awaited(self, session: SessionState) -> bool:
        """裏の処理も待っていた保留は、その終わりでCLIが次のターンを始めうるため、ここでは確定しない。
        pyfltr: allow-comment(判断の理由)
        """
        hold = session.hold
        return (
            isinstance(hold, turn_state.BackgroundWait)
            and hold.children_only
            and not session.children.ended
            and not has_pending_auto_resume_targets(session)
            and not session.codex_terminal_subagent_thread_ids
            and not session.needs_codex_self_message_repair
            and not result_contract.is_session_wait_statement(session, hold.result.get("agent_message"))
        )

    @override
    async def _observe_children(self, session: SessionState) -> set[str]:
        return set()

    @override
    def _children_to_deliver(self, session: SessionState) -> set[str]:
        if any(task.waits_for_children for task in session.live_tasks.values()) or resume_waits.cli_turn_may_continue(session):
            return set()
        if final := super()._children_to_deliver(session):
            return final
        overdue = datetime.datetime.now().astimezone() - datetime.timedelta(seconds=resume_waits.CHILD_RESULT_GRACE_SECONDS)
        children = session.children
        return {child for child in children.ended if datetime.datetime.fromisoformat(children.since[child]) <= overdue}.union(
            children.noticed
        )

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
        threads = [child for child in identifiers if not agents_db.is_agent_id(child)]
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
                return batch, wait_summary.render(
                    rows, notices_reference=reference, for_resume=True, reference_only=session.engine == "codex"
                )

            batch, summary = await run_file_operation(prepare)
            if session.pending_result is not pending or session.interrupt_requested:
                return
            if batch is None:
                if summary:
                    await self._deliver_child_results(session, identifiers, unobserved, summary)
                return
            # 終わった子の一覧と伝えた印は、送る直前のこの1回の読み取りだけから決める。
            # 本文を作る間に終わった子は、次の巡回で終了も反映してから送る。 pyfltr: allow-comment(判断の理由)
            current = session.read_children()
            if not early.difference(identifiers) <= current.working:
                return
            silent = {child: current.silent[child] for child in children if child in current.silent}
            if silent:
                summary += f"止められ、最後のターンの結果を残さずに終わった子: {', '.join(silent)}\n"
            shown = {row["session_id"] for row in batch.rows}
            if not summary and not threads:
                return
            if summary and threads:
                summary += f"別に結果を確認するセッション・スレッド: {', '.join(threads)}\n"
            told = [child for child in identifiers if child in threads or child in silent or child in shown]
            self._sent = _Sent(session.turn_seq, frozenset(batch.consumed), frozenset(silent.values()))
            try:
                delivered = await self._deliver_child_results(session, told, unobserved, summary)
                # 開始の返事が遅れても、受け取った親が参照先を開けるようにする。 pyfltr: allow-comment(判断の理由)
                if delivered is not False:
                    files.pop_all()
                if delivered and (batch.consumed or silent):
                    agents_db.consume(self._connection, batch.consumed, told=silent.values())
                    await run_file_operation(route.record_runner_rows, batch.items())
            finally:
                self._sent = None
