"""MCPの待機操作で、保持するsessionの終了と保持期限内の結果を待って返す処理。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Collection
from typing import Any, cast

from agent_toolkit._agents_server import (
    manager_recovery,
    manager_types,
    notice_inbox,
    retained_results,
)
from agent_toolkit._agents_server.responses import (
    turn_elapsed_seconds,
)
from agent_toolkit._agents_server.state import (
    SessionState,
)
from agent_toolkit._common import display_time
from agent_toolkit._common import wait_schedule as _wait_schedule

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


def _wait_event(session_id: str, response: manager_types.ResultState, *, inherited: bool) -> manager_types.WaitEvent:
    event: manager_types.WaitEvent = {"session_id": session_id, **response}
    if inherited and event.get("status") == "expired":
        event["status"] = "running"
    return event


class ManagerWait(manager_recovery.ManagerRecovery):
    """保持するsessionの終了と保持期限内の結果を待ち、到着した結果と通知を返す。"""

    async def switch_unstarted_candidate(self, session: SessionState) -> bool:
        return False

    async def _resolve_wait_timeout(self, request_bucket: str) -> float:
        """bucketごとに省略時に使う待機上限を導出し、同じbucketの以降の呼び出しへ再利用する。

        導出は`claude auth status`の実行を伴い得るため、イベントループ上で直接実行しない。
        """
        cached = self._wait_timeouts.get(request_bucket)
        if cached is not None:
            return cached
        resolved = await asyncio.to_thread(_wait_schedule.get_wait_timeout, request_bucket)
        self._wait_timeouts[request_bucket] = resolved
        return resolved

    def _wait_target_ids(self) -> list[str]:
        """待機の対象となる保持中sessionを識別子順に返す。

        未回収の終了時の結果を持つ破棄済みまたは期限切れsessionも対象へ含め、
        委譲元が回収する前に結果本文を失わないようにする。
        """
        targets = set(self.sessions) | set(self._pending_resumes) | self._recovery_targets
        for session_id, resume_state in (*self.expired_sessions.items(), *self.stopped_sessions.items()):
            if self._stopped_result_response(resume_state) is not None:
                targets.add(session_id)
        return sorted(targets)

    def _result_with_notices(
        self, result: manager_types.ResultState, notices: list[notice_inbox.PendingNotice]
    ) -> manager_types.ResultState:
        self._deliver_notices(cast(dict[str, Any], result), notices)
        return result

    async def _retained_result_response(self, session_id: str, *, collector: str) -> manager_types.ResultState | None:
        """破棄済みまたは期限切れsessionの未回収の終了時の結果だけを返す。"""
        stopped_state = await self._resolve_stopped_session(session_id)
        if stopped_state is not None:
            if self._stopped_result_response(stopped_state) is None:
                return None
            notices = await self._read_registry_notices(session_id)
        else:
            expired = await self._resolve_expired_session(session_id)
            if expired is None or self._stopped_result_response(expired) is None:
                return None
            notices = await self._read_notices(session_id)
        try:
            if stopped_state is not None:
                response = await self._take_stopped_result(session_id, stopped_state, collector=collector)
            else:
                response = await self._expired_result_response(session_id, collector=collector)
        except retained_results.ResultBeingCollected:
            return self._result_with_notices({"status": "running", "progress": ""}, notices)
        if response is None or "agent_message" not in response:
            response = self._result_with_notices({"status": "expired"}, notices)
            return response if "notices" in response else None
        return self._result_with_notices(cast(manager_types.ResultState, response), notices)

    async def _collect_wait_result(self, session: SessionState) -> manager_types.ResultState | None:
        if not session.result_available or session.result_delivered:
            return None
        turn = session.turn_seq, session.finalized_at
        response = await self._result_response_async(session)
        if (
            self.sessions.get(session.session_id) is not session
            or turn != (session.turn_seq, session.finalized_at)
            or not session.result_available
            or session.result_delivered
        ):
            return None
        if self._status_writer is not None:
            # 存在確認と消費の間に別の親が回収できるため、本文の返却可否は排他回収の結果だけで決める。
            await self._status_writer.retain_result_async(session)
            if self.sessions.get(session.session_id) is not session:
                # 期限解放の保存はconditionの外側で待ち、退避した結果として回収する。
                return None
            claimed, error = await self._status_writer.take_result_async(
                session.session_id, collector="mcp-wait", expected_turn_seq=turn[0], expected_finalized_at=turn[1]
            )
            if error is not None:
                raise RuntimeError(f"終了時の結果を回収できません: {session.session_id}: {error}")
            if claimed is None:
                if turn == (session.turn_seq, session.finalized_at):
                    session.result_delivered = True
                    session.touch()
                return None
        if turn == (session.turn_seq, session.finalized_at):
            session.result_delivered = True
            session.touch()
        _LOG.info("result_collected session_id=%s collector=mcp-wait", session.session_id)
        return cast(manager_types.ResultState, response)

    async def wait(
        self, *, inherited_targets: Collection[str] | None = None, inherited_deadline: float | None = None
    ) -> dict[str, Any]:
        """委譲先の終了を待ち、終了時だけ結果本文を返す。

        引数を受け取らない。対象は本MCPサーバープロセスが保持する起動中のsession全体とし、最初に終了した1件の結果を返す。
        残るsessionの終了時の結果は次の呼び出しまで保持する。
        待機上限はプロンプトキャッシュの保持期間から導出した値とし、委譲先として起動されたセッションでは240秒を上限とする。
        この上限へ達した応答は`status`と`elapsed_seconds`を返す。
        保持中のsessionの最終活動時刻と停滞の印は`show`が返す。待機せずに現状態を確認する場合は`show`を発行する。
        完了通知で同じセッションへ再開できる待機は、対象の種類・件数によらず、
        `atk agents wait`をホストのバックグラウンドタスクとして起動する。
        通知による再開がない環境では、委譲元は公開された待機手段で終了を確定する。
        起動と回収は`agent-toolkit:delegate/references/wait.md`「待機区間の構成」に従う。
        委譲先がバックグラウンドタスクを残してturnを終えた場合は、同じsessionを一度だけ自動的に再開し、再開したturnの終了まで待つ。
        委譲元はバックグラウンドタスクの完了後に`send_message`で再開を指示しない。
        終了前に`status: running`が返った場合は、本ツールを再発行して待機を継続する。
        終了時の結果は委譲元が最初の呼び出しで受領するまで保持し、経過時間では解放しない。
        受領した終了時の結果のsessionを破棄する場合は`stop`を発行する。
        未回収の結果、実行中・保留中の作業、再開対象がなくなった場合は、`status`が`expired`の応答を返す。
        委譲先が実行中に`atk agents notify`で送った通知が未回収である場合は、終了前でもその通知を`notices`へ載せて復帰する。
        再待機の要否は`status`で判定する。
        `status`が`completed`、`failed`、`interrupted`のいずれかである応答は終了であり、`notices`を含む場合も結果本文とともに受領して本ツールを再発行しない。
        応答へ載せた通知は回収済みとして再び返さない。
        """
        return dict(await self._wait_response(inherited_targets, inherited_deadline))

    async def _wait_response(
        self, inherited_targets: Collection[str] | None, inherited_deadline: float | None
    ) -> manager_types.WaitEvent | manager_types.Expired:
        inherited = inherited_targets is not None
        if not inherited:
            await self._drain_diagnostics()
        loop = asyncio.get_running_loop()
        if inherited:
            deadline = inherited_deadline if inherited_deadline is not None else loop.time()
        else:
            timeout = await self._resolve_wait_timeout("main")
            deadline = loop.time() + timeout
        ordered_ids = self._wait_target_ids()
        if inherited_targets is not None:
            ordered_ids = [identifier for identifier in ordered_ids if identifier in inherited_targets]
        # 保留中の結果を進める判定は待機の刻みごとに1回だけ行う。
        # backendはバックグラウンドタスクの完了通知で受け取った再開turnの結果へ保留中の結果を差し替えるため、
        # 通知のたびに判定するとその差し替えの前に保留中の結果を確定してしまう。
        advance_pending = True

        while True:
            if self._recovery_errors and not inherited:
                identifier, error = self._recovery_errors.popitem()
                raise RuntimeError(
                    f"子の自動復旧に失敗しました: {identifier}: {error}。次の操作: {self._recovery_next_action(identifier)}"
                ) from error
            if not inherited:
                await self._drain_candidate_records()
            for session_id in ordered_ids:
                (await self._resolve_expired_session(session_id))
                await self._wait_for_resource_release(session_id)
            if not inherited and self._status_writer is not None:
                await self._status_writer.drain()
            for session_id in ordered_ids:
                retained_response = await self._retained_result_response(session_id, collector="mcp-wait")
                if retained_response is not None:
                    return _wait_event(session_id, retained_response, inherited=inherited)
                session = self.sessions.get(session_id)
                if not inherited and session is not None and advance_pending:
                    await self._advance_child_session_wait(session)
            advance_pending = False
            if not inherited:
                for session in tuple(self.sessions.values()):
                    await session.drain_registration()
                await self._drain_candidate_records()
                if self._status_writer is not None:
                    await self._status_writer.drain()
            if not inherited:
                switched = False
                for session_id in ordered_ids:
                    failed = self.sessions.get(session_id)
                    if failed is not None and failed.result_available and not failed.result_delivered:
                        switched = await self.switch_unstarted_candidate(failed) or switched
                if switched:
                    ordered_ids = self._wait_target_ids()
                    continue
            async with contextlib.nullcontext() if inherited else self._condition:
                if not inherited and (
                    self._candidate_tasks or any(session.registration_pending for session in self.sessions.values())
                ):
                    continue
                terminal: list[SessionState] = []
                for session_id in ordered_ids:
                    candidate = self.sessions.get(session_id)
                    if candidate is not None and candidate.result_available and not candidate.result_delivered:
                        terminal.append(candidate)
                terminal.sort(key=lambda candidate: (display_time.iso_sort_key(candidate.finalized_at), candidate.session_id))
                for session in terminal:
                    notices = await self._read_notices(session.session_id)
                    try:
                        response = await self._collect_wait_result(session)
                    except retained_results.ResultBeingCollected:
                        response = manager_types.ResultState(status="running", progress="")
                    if response is not None:
                        return _wait_event(
                            session.session_id,
                            self._result_with_notices(response, notices),
                            inherited=inherited,
                        )
                    if notices:
                        response = self._deliver_notices(
                            await self._result_response_async(session, include_result=False), notices
                        )
                        if "notices" in response:
                            return _wait_event(
                                session.session_id, cast(manager_types.ResultState, response), inherited=inherited
                            )
                    if not inherited:
                        break
                if terminal and not inherited:
                    continue

                for session_id in ordered_ids:
                    session = self.sessions.get(session_id)
                    if session is None:
                        if session_id not in self._recovery_targets:
                            continue
                        notices = await self._read_registry_notices(session_id)
                        response = self._deliver_notices({"status": "running", "progress": ""}, notices)
                    else:
                        notices = await self._read_notices(session_id)
                        if not notices:
                            continue
                        response = self._deliver_notices(
                            await self._result_response_async(session, include_result=False), notices
                        )
                    if "notices" in response:
                        return _wait_event(session_id, cast(manager_types.ResultState, response), inherited=inherited)

                retained = [
                    session
                    for session_id in ordered_ids
                    if (session := self.sessions.get(session_id)) is not None
                    and (session.reply_start_pending or not (session.result_available and session.result_delivered))
                ]
                pending_ids = [session_id for session_id in ordered_ids if session_id in self._pending_resumes]
                observed_ids = [identifier for identifier in ordered_ids if identifier in self._recovery_targets]
                if inherited:
                    observed_ids.extend(
                        session_id
                        for session_id in ordered_ids
                        if (previous := self.stopped_sessions.get(session_id) or self.expired_sessions.get(session_id))
                        is not None
                        and self._stopped_result_response(previous) is not None
                    )
                if not retained and not pending_ids and not observed_ids:
                    # 旧rootの結果の復元は上のI/O待機中にも完了する。復元済み本文を回収してから終了を判定する。
                    if any(
                        self._stopped_result_response(previous) is not None
                        for identifier in ordered_ids
                        if (previous := self.stopped_sessions.get(identifier)) is not None
                    ):
                        continue
                    if not ordered_ids:
                        return {"status": "expired"}
                    session_id = ordered_ids[0]
                    return {"session_id": session_id, "status": "expired"}

                remaining = deadline - loop.time()
                if remaining <= 0:
                    if not retained:
                        if observed_ids:
                            return {"session_id": observed_ids[0], "status": "running", "progress": ""}
                        session_id = pending_ids[0]
                        response = await self._pending_resume_status(self._pending_resumes[session_id])
                        return _wait_event(session_id, response, inherited=inherited)
                    undelivered = next((candidate for candidate in retained if not candidate.result_delivered), None)
                    if undelivered is not None:
                        return _wait_event(
                            undelivered.session_id,
                            cast(
                                manager_types.ResultState, await self._result_response_async(undelivered, include_result=False)
                            ),
                            inherited=inherited,
                        )
                    session = retained[0]
                    timeout_response: manager_types.WaitEvent = {
                        "session_id": session.session_id,
                        "status": "running",
                        "progress": "",
                    }
                    elapsed_seconds = turn_elapsed_seconds(session.started_at)
                    if elapsed_seconds is not None:
                        timeout_response["elapsed_seconds"] = elapsed_seconds
                    return timeout_response
                interval = 0.1 if any(candidate.awaiting_auto_resume for candidate in retained) else 1.0
                try:
                    if inherited:
                        await asyncio.sleep(min(interval, remaining))
                        if loop.time() >= deadline:
                            identifier = retained[0].session_id if retained else (observed_ids or pending_ids)[0]
                            return {"session_id": identifier, "status": "running", "progress": ""}
                    else:
                        await asyncio.wait_for(self._condition.wait(), timeout=min(interval, remaining))
                except TimeoutError:
                    advance_pending = True
