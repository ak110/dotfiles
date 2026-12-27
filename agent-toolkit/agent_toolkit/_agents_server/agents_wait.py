from __future__ import annotations

import dataclasses
import json
import logging
import os
import pathlib
import sys
import time
from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard

from agent_toolkit._agents_server import (
    admission,
    continuation_wait,
    delegation_ownership,
    logging_config,
    notice_inbox,
    owner_lost,
    result_projection,
    retained_results,
    runner_wait,
    session_listing,
    shared_layout,
    shared_roots,
    state,
    wait_journal,
    wait_origins,
    wait_output,
    wait_status,
    wait_summary,
    wait_targets,
)
from agent_toolkit._agents_server.wait_exit import WaitExit
from agent_toolkit._atk import managed_temp as _managed_temp
from agent_toolkit._atk import outcome
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common import (
    agents_capacity,
    agents_db,
    delivery_diagnostic,
    quota_failure,
    service_distribution,
    session_registry,
    status_reader,
)
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.next_action import ActionableError, recover_from_failure
from agent_toolkit._common.wait_schedule import get_cli_wait_timeout
lazy from agent_toolkit._agents_server import agents_wait_changes

_LOG = logging.getLogger("agent-toolkit.agents-server.wait")
_POLL_SCHEDULE = ((30.0, 1.0), (120.0, 2.0))
_POLL_MAX_SECONDS = 5.0
_LOCK_WAIT_SECONDS = 0.5

_VACANCY_SECONDS = 10.0
"""1回ごとに全会話の状態を数えるため、結果の確認より長くする。 pyfltr: allow-comment(判断の理由)"""
_VACANCY_NEXT_ACTION = (
    "満員で断られていた担当を始められる。その時に始めたい順に、断られるまで続けて頼む。断られたら、もう一度待つ"
)
_STILL_FULL_NEXT_ACTION = "満員で断られた起動は、まだ始められない。同じ`atk agents wait`を再発行し、空きを待つ"


def _poll_seconds(elapsed: float) -> float:
    for until, seconds in _POLL_SCHEDULE:
        if elapsed < until:
            return seconds
    return _POLL_MAX_SECONDS


_READ_FAILURE_NEXT_ACTION = recover_from_failure(
    component="待機結果の読取",
    evidence="診断と結果ファイル",
    first_step="`atk agents show <session_id>`で対象とファイルの権限・内容を確認してください",
    retry="結果を読み取れる状態に戻してから`atk agents wait`を再実行してください",
)
_ABSENT_TARGETS_NEXT_ACTION = "委譲先を起動してから`atk agents wait`を実行してください。"
_IDENTITY_NEXT_ACTION = (
    "担当を起動した会話の中で実行し直すか、起動の応答の`root_session_id`を`--root-session-id <値>`へ渡して再実行してください。"
)
_BODY_FILE_NEXT_ACTION = (
    "取り出した結果は保持しているため、managed-tempへ書き込めない原因（容量や権限）を解消してから"
    "`atk agents wait`を再実行し、同じ結果を受け取る"
)


def _preceding_wait_next_action(journal: pathlib.Path) -> str:
    return (
        "先行する`atk agents wait`のバックグラウンドタスクの出力を読み、その終了後に再実行する。"
        f"出力を失った場合は、案内の記録 {journal} の末尾の行の`row`の`agent_message_path`の本文を読む"
    )


def _rerun_wait_next_action(elapsed: Mapping[str, int | None]) -> str:
    known = [f"{session_id} {seconds}秒" for session_id, seconds in elapsed.items() if seconds is not None]
    since_start = f"担当の開始からの経過（{'、'.join(known)}）" if known else "担当の開始からの経過"
    return (
        f"{since_start}を見込みと比べ、見込みを超えていれば成果物の側（コミット、CIのrun、出力ファイル）を観測して"
        "進め方を確かめてから、同じ`atk agents wait`を再発行する"
    )


class JournalRow(TypedDict):
    session_id: str
    status: NotRequired[object]
    turn_seq: NotRequired[int]
    agent_message_path: NotRequired[str]
    notice_path: NotRequired[str]
    next_action: NotRequired[str]
    quota_failure: NotRequired[quota_failure.PublicFailure | quota_failure.Authentication]
    delivery_diagnostic: NotRequired[delivery_diagnostic.DeliveryDiagnostic]
    undelivered_reply: NotRequired[bool]


class RunningSession(TypedDict):
    status: Literal["running"]


def _is_running(session: Mapping[str, Any]) -> TypeGuard[RunningSession]:
    return session.get("status") == "running"


def _timeout_next_action(elapsed: Mapping[str, int | None], running: Mapping[str, RunningSession]) -> str:
    holds = {}
    for session_id, session in running.items():
        if (limit := wait_status.held_usage_limit(session)) is not None:
            holds[session_id] = wait_output.usage_limit_hold(
                session.get("engine"), limit.get("limit_type"), limit.get("resets_at")
            )
    if not holds:
        return _rerun_wait_next_action(elapsed)
    held = "、".join(f"{session_id}: {limit}" for session_id, limit in holds.items())
    action = f"{held}で保留中。{wait_output.USAGE_LIMIT_WAIT}。{wait_output.USAGE_LIMIT_HANDOFF}"
    others = {session_id: seconds for session_id, seconds in elapsed.items() if session_id not in holds}
    if others:
        action += f"。保留中以外の担当（{'、'.join(others)}）は、" + _rerun_wait_next_action(others)
    return action


def _activity_summary(sessions: Iterable[RunningSession]) -> session_listing.ActivitySummary:
    activities = (
        {
            "status": "running",
            "seconds_since_activity": result_projection.elapsed_seconds(row.get("updated_at") or row.get("started_at")),
        }
        for row in sessions
    )
    return session_listing.activity_summary(activities)


def fail(message: str, code: WaitExit, *, next_action: str, session_id: str | None = None) -> int:
    _LOG.info("wait_return reason=abnormal code=%d session_id=%s", code, session_id or "none")
    outcome.report_failure(message, next_action=next_action)
    return code


def wait_for_result(
    *,
    environment: Mapping[str, str] | None = None,
    state_root: pathlib.Path | None = None,
    root_session_id: str | None = None,
    requested_ids: Iterable[str] = (),
    deadline: float | None = None,
    receipt: pathlib.Path | None = None,
) -> int:
    logging_config.configure_logging()
    env = os.environ if environment is None else environment
    try:
        identity = shared_roots.resolve_wait_identity(env, root_session_id, state_root)
    except ValueError as error:
        return fail(
            f"agents_serverの待機ルートまたは状態書込主体を解決できません: {error}",
            WaitExit.ROOT_UNRESOLVED,
            next_action=error.next_action if isinstance(error, ActionableError) else _IDENTITY_NEXT_ACTION,
        )
    if identity is None:
        return fail(
            "agents_serverの状態ディレクトリを解決できません。", WaitExit.ROOT_UNRESOLVED, next_action=_IDENTITY_NEXT_ACTION
        )
    started = time.monotonic()
    if deadline is None:
        deadline = started + get_cli_wait_timeout("main")
    route = _Route(
        root_session_id=identity.root_session_id,
        writer=identity.file_name,
        recipient=shared_roots.wait_recipient(env, identity.root_session_id),
        state_root=state_root,
        scope=env.get(service_distribution.SCOPE_ENV),
        runner_agent=env.get(agents_db.AGENT_ENV),
        leaves_vacancy=bool(env.get(agents_capacity.LEAVE_VACANCY_ENV)),
        receipt=receipt,
    )
    released_interruptions: list[wait_summary.InterruptedTarget] = []
    resolving = time.perf_counter()
    origins, _transferred, target_error = route.origins(released_interruptions)
    if target_error is not None:
        message, code, next_action = target_error
        return fail(message, code, next_action=next_action)
    requested = set(requested_ids)
    runner_ids = route.runner_targets() if requested or not origins else []
    if requested and (code := route.check_requested(requested, origins, runner_ids, released_interruptions)) is not None:
        return code
    ordered_ids = sorted(origins)
    own_sessions = wait_status.read_sessions(route.own_status_path)
    if (
        not ordered_ids
        and not runner_ids
        and (not route.own_status_path.exists() or own_sessions is not None)
        and not route.refused()
    ):
        return route.absent(released_interruptions)
    _LOG.info(
        "wait_start targets=%s origins=%s %s resolution_seconds=%.3f registered_only=%s",
        ",".join(ordered_ids) or "none",
        ";".join(f"{session_id}:{','.join(sorted(origins[session_id]))}" for session_id in ordered_ids) or "none",
        route.diagnostic,
        time.perf_counter() - resolving,
        (route.memo.counts or {}).get("registered_only"),
    )
    if is_human_terminal():
        print(f"終了時の結果・通知を待機中: {', '.join(ordered_ids) or route.writer}", file=sys.stderr, flush=True)
    lock_directory = shared_layout.status_directory(route.root_session_id, state_root) / "wait-locks"
    lock_directory.mkdir(parents=True, exist_ok=True)
    with ExitStack() as resources, (lock_directory / f"{route.writer}.lock").open("a+b") as lock_file:
        contended_at: float | None = None
        while True:
            try:
                acquire_lock(lock_file, blocking=False)
                break
            except OSError:
                now = time.monotonic()
                if contended_at is None:
                    contended_at = now
                    _LOG.info("wait_lock_wait_start %s", route.diagnostic)
                remaining = deadline - now
                if remaining <= 0:
                    _LOG.info("wait_lock_wait_end result=expired waited_seconds=%.3f %s", now - contended_at, route.diagnostic)
                    return fail(
                        f"同じ宛先の先行する待機が待機期限まで続いています: owner={route.writer}, "
                        f"targets={','.join(ordered_ids) or 'none'}",
                        WaitExit.PRECEDING_WAIT,
                        next_action=_preceding_wait_next_action(wait_journal.journal_path(route.root_session_id, state_root)),
                    )
                time.sleep(min(1.0, remaining))
        try:
            if contended_at is not None:
                waited = time.monotonic() - contended_at
                _LOG.info("wait_lock_wait_end result=acquired waited_seconds=%.3f %s", waited, route.diagnostic)
            if requested:
                origins, _transferred, target_error = route.origins(released_interruptions)
                if target_error is not None:
                    message, code, next_action = target_error
                    return fail(message, code, next_action=next_action)
                ordered_ids = sorted(origins)
            wait_targets.retain_wait_targets(route.root_session_id, route.writer, ordered_ids, state_root)
            wakeup = resources.enter_context(route.observe(ordered_ids)) if deadline > started else None
            return route.wait(
                ordered_ids, released_interruptions, wakeup, requested=requested, started=started, deadline=deadline
            )
        finally:
            release_lock(lock_file)


def _may_contain(identifiers: set[str] | None, session_id: str) -> bool:
    return identifiers is None or session_id in identifiers


@dataclasses.dataclass(frozen=True)
class _Collected:
    root: str
    keys: list[str]
    row: dict[str, Any]
    result: retained_results.Queued | None
    notices: list[notice_inbox.PendingNotice]


def resume_route(root: str, recipient: str, files: ExitStack) -> _Route:
    route = _Route(root_session_id=root, writer=f"{recipient}.json", recipient=recipient, state_root=None)
    route.body_writer = wait_output.BodyFileWriter(recipient, provisional=files)
    return route


class _Route:
    def __init__(
        self,
        *,
        root_session_id: str,
        writer: str,
        recipient: str | None,
        state_root: pathlib.Path | None,
        scope: str | None = None,
        runner_agent: str | None = None,
        leaves_vacancy: bool = False,
        receipt: pathlib.Path | None = None,
    ) -> None:
        self.root_session_id = root_session_id
        self.scope = scope
        self.writer = writer
        self.recipient = recipient
        self.runner_agent = runner_agent
        self.receipt = receipt
        self.body_writer = wait_output.BodyFileWriter()
        self.asker = None if leaves_vacancy else runner_agent or recipient
        self.vacancy_due = 0.0
        self.state_root = state_root
        self.own_status_path = shared_layout.status_directory(root_session_id, state_root) / writer
        self.result_directory = shared_layout.results_directory(root_session_id, state_root)
        self.watched_ids: set[str] = set()
        self.watched_files: set[pathlib.Path] = set()
        self.memo = wait_origins.Memo()
        self.diagnostic = f"pid={os.getpid()} root={root_session_id} writer={writer} recipient={recipient} scope={scope}"

    def origins(
        self, interrupted: list[wait_summary.InterruptedTarget]
    ) -> tuple[dict[str, set[str]], dict[str, delegation_ownership.Transfer], tuple[str, WaitExit, str] | None]:
        return wait_origins.target_origins(
            self.own_status_path,
            self.result_directory,
            self.root_session_id,
            self.writer,
            self.state_root,
            interrupted,
            recipient_session_id=self.recipient,
            memo=self.memo,
        )

    def refused(self) -> bool:
        return admission.refused(self.asker, self.state_root)

    def announce_vacancy(self, now: float) -> bool:
        if self.asker is None or now < self.vacancy_due:
            return False
        self.vacancy_due = now + _VACANCY_SECONDS
        with admission.vacancy(self.asker, self.state_root) as vacant:
            if vacant:
                print(json.dumps({"status": "vacancy", "next_action": _VACANCY_NEXT_ACTION}, ensure_ascii=False), flush=True)
        return vacant

    def runner_targets(self) -> list[str]:
        return runner_wait.targets(self.root_session_id, self.writer, self.recipient, self.state_root, parent=self.runner_agent)

    def check_requested(
        self,
        requested: set[str],
        origins: Iterable[str],
        runner_ids: list[str],
        interrupted: list[wait_summary.InterruptedTarget],
        reported: set[str] | None = None,
    ) -> int | None:
        missing = requested.difference(origins, runner_ids, (item["session_id"] for item in interrupted))
        complete = missing == requested
        if reported is not None:
            reported.intersection_update(missing)
            missing -= reported
        if not missing:
            return WaitExit.COLLECTED if complete else None
        roots = {self.root_session_id}
        if self.recipient is not None:
            roots.update(
                grant.source_root
                for grant in self.memo.children(self.recipient, self.state_root)
                if grant.session_id in missing
            )
        receipts = {}
        for root in roots:
            receipts.update(
                wait_journal.last_results(wait_journal.journal_path(root, self.state_root), self.recipient, missing)
            )
        if unknown := missing - receipts.keys():
            message = f"この会話の待機対象に含まれない担当のID: {', '.join(sorted(unknown))}"
            if interrupted:
                message += "; " + wait_summary.interrupted_targets_text(interrupted)
            return fail(
                message,
                WaitExit.USAGE,
                next_action="担当のIDを確かめるか、IDを省いて`atk agents wait`で全担当を待つ",
            )
        if reported is None and not complete:
            return None
        for session_id in sorted(missing):
            print(json.dumps(receipts[session_id], ensure_ascii=False, separators=(",", ":")), flush=True)
        if reported is not None:
            reported.update(missing)
        return WaitExit.COLLECTED if complete else None

    def awaiting_replies(self, ordered_ids: Iterable[str]) -> list[continuation_wait.ReplyNotice]:
        runner_agents = agents_db.receivable(
            self.root_session_id, self.writer, self.recipient, self.state_root, parent=self.runner_agent
        )
        return continuation_wait.continuation_notices(self.recipient, set(ordered_ids), self.state_root, runner_agents)

    def runner_result_row(
        self, session_id: str, payload: dict[str, Any], notices: list[dict[str, str]]
    ) -> dict[str, Any] | int:
        end = payload["turn_seq"], payload["finalized_at"]
        result = retained_results.project_retained_result(payload, self.state_root)
        row = self.result_row(session_id, result, notices, end, self.body_writer, [])
        if not isinstance(row, int) and payload.get("label"):
            row["label"] = payload["label"]
        return row

    def record_runner_rows(self, items: list[tuple[list[str], dict[str, Any]]]) -> None:
        for _keys, row in items:
            if row.get("notices") and "notice_path" not in row:
                _write_notice_body(row, wait_output.BodyFileWriter(), row["session_id"], row["notices"])
        rows = [(keys, self._journal_row(row)) for keys, row in items]
        wait_journal.record(self.root_session_id, rows, recipient=self.recipient, state_root=self.state_root)

    def absent(self, interrupted: list[wait_summary.InterruptedTarget]) -> int:
        awaiting = [dict(row) for row in self.awaiting_replies(())]
        if awaiting:
            print("\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in awaiting), flush=True)
        message = f"待機対象の登録が0件で、保持中のセッションも0件です: owner={self.writer}"
        message += "; 判定値: " + wait_origins.absent_diagnostics(
            self.root_session_id, self.writer, self.recipient, self.state_root, self.scope, self.memo.counts
        )
        if interrupted:
            message += "; " + wait_summary.interrupted_targets_text(interrupted)
        _LOG.info("wait_return reason=absent owner=%s", self.writer)
        return fail(message, WaitExit.ABSENT, next_action=_ABSENT_TARGETS_NEXT_ACTION)

    def observe(self, ordered_ids: list[str]) -> Any:
        notices = shared_layout.notices_directory(self.root_session_id, self.state_root)
        owned_targets = shared_layout.wait_targets_directory(self.root_session_id, self.writer, self.state_root)
        registry_directory = session_registry.registry_directory(self.state_root)
        self.watched_ids = set(ordered_ids)
        self.watched_files = delegation_ownership.change_paths(self.state_root)
        self.watched_files.update(registry_directory / f"{session_id}.json" for session_id in ordered_ids)
        writer = self.writer

        def accepts_change(path: pathlib.Path) -> bool:
            if path.parent == owned_targets:
                return True
            if path.parent == notices:
                return path.name.partition(".")[0] in self.watched_ids
            session_id = shared_layout.result_session_id(path)
            if session_id is None:
                return False
            if session_id in self.watched_ids:
                return True
            result, _ = wait_status.read_result(path)
            return result is not None and result.get("owner_status_file", "root.json") == writer

        return agents_wait_changes.observe(
            {self.result_directory, notices, owned_targets}, self.watched_files, accepts=accepts_change
        )

    def wait(
        self,
        ordered_ids: list[str],
        released_interruptions: list[wait_summary.InterruptedTarget],
        wakeup: Any,
        *,
        requested: set[str],
        started: float,
        deadline: float,
    ) -> int:
        registry_directory = session_registry.registry_directory(self.state_root)
        runner_seen = False
        reported: set[str] = set()
        while True:
            if wakeup is not None:
                wakeup.clear()
            current_origins, transferred, target_error = self.origins(released_interruptions)
            if target_error is not None:
                message, code, next_action = target_error
                return fail(message, code, next_action=next_action)
            # 待機中の対象不在は、全対象の登録簿が終了を示す場合だけ確定する。
            # 状態投影の消失と登録簿の不在は待機開始後にセッションを喪失した根拠にならないため、その場合は待機上限まで待つ。
            # pyfltr: allow-comment(判断の理由)
            runner_ids = self.runner_targets()
            if requested:
                active = set(ordered_ids).union(current_origins)
                code = self.check_requested(requested, active, runner_ids, released_interruptions, reported)
                if code is not None:
                    return code
            runner_seen = runner_seen or bool(runner_ids)
            if (
                (ordered_ids or runner_seen)
                and not runner_ids
                and not current_origins
                and all(
                    session_registry.resolve(session_id, state_root=self.state_root).phase in session_registry.END_PHASES
                    for session_id in ordered_ids
                )
                and not self.refused()
            ):
                released_interruptions.extend(
                    item
                    for session_id in ordered_ids
                    if session_id not in {entry["session_id"] for entry in released_interruptions}
                    and (
                        item := wait_summary.interrupted_target(
                            session_id, session_registry.resolve(session_id, state_root=self.state_root), self.state_root
                        )
                    )
                    is not None
                )
                return self.absent(released_interruptions)
            for session_id in sorted(set(current_origins) - set(ordered_ids)):
                self.watched_files.add(registry_directory / f"{session_id}.json")
                self.watched_ids.add(session_id)
                ordered_ids.append(session_id)
                ordered_ids.sort()
                if is_human_terminal():
                    print(f"終了時の結果・通知の待機対象を追加: {session_id}", file=sys.stderr, flush=True)
                wait_targets.retain_wait_targets(self.root_session_id, self.writer, [session_id], self.state_root)
                _LOG.info(
                    "wait_target_added session_id=%s origins=%s %s",
                    session_id,
                    ",".join(sorted(current_origins[session_id])),
                    self.diagnostic,
                )
            lock_deadline = min(deadline, time.monotonic() + _LOCK_WAIT_SECONDS)
            delivered = runner_wait.collect(
                runner_ids, self.runner_result_row, self.record_runner_rows, self.state_root, self.receipt
            )
            if delivered is None:
                return WaitExit.BODY_FILE_UNWRITABLE
            outcome = self.collect(ordered_ids, current_origins, transferred, lock_deadline)
            if outcome is not None:
                return outcome
            if delivered:
                _LOG.info("wait_return reason=collected runner_count=%d", delivered)
                return WaitExit.COLLECTED
            now = time.monotonic()
            if self.announce_vacancy(now):
                _LOG.info("wait_return reason=vacancy asker=%s", self.asker)
                return WaitExit.COLLECTED
            remaining = deadline - now
            if remaining <= 0:
                if requested and not requested.isdisjoint(runner_ids):
                    runner_ids = self.runner_targets()
                    code = self.check_requested(requested, ordered_ids, runner_ids, released_interruptions, reported)
                    if code is not None:
                        return code
                return self.timeout([*ordered_ids, *runner_ids])
            poll_delay = _poll_seconds(now - started)
            if wakeup is None:
                time.sleep(min(poll_delay, remaining))
            # ランナーの担当の終わりはファイルの変更として届かないため、短い周期で確かめる。
            # pyfltr: allow-comment(判断の理由)
            elif wakeup.wait(min(poll_delay if runner_ids else _POLL_MAX_SECONDS, remaining)):
                throttle = min(now + poll_delay, deadline) - time.monotonic()
                if throttle > 0:
                    time.sleep(throttle)

    def timeout(self, ordered_ids: list[str]) -> int:
        status_paths = shared_layout.list_status_files(self.root_session_id, self.state_root)
        selected = next(
            (
                session_id
                for session_id in ordered_ids
                if wait_status.session_is_retained(status_paths, session_id) is not False
            ),
            ordered_ids[0] if ordered_ids else None,
        )
        agent = agents_db.read(selected, self.state_root) if agents_db.is_agent_id(selected) and selected is not None else None
        if agent is not None:
            response = wait_status.running_response(selected, wait_status.row_activity(agent))
            if agent.get("label"):
                response["label"] = agent["label"]
        else:
            response = wait_status.running_response(
                selected, {} if selected is None else wait_status.session_output_activity(status_paths, selected)
            )
        elapsed = {
            session_id: wait_status.seconds_since_start(status_paths, session_id, self.state_root) for session_id in ordered_ids
        }
        if selected is not None:
            wait_status.add_session_label(response, status_paths, selected)
            if elapsed.get(selected) is not None:
                response["seconds_since_start"] = elapsed[selected]
        running = self.running_sessions(ordered_ids)
        if self.refused():
            response["next_action"] = _STILL_FULL_NEXT_ACTION
            if ordered_ids:
                response["next_action"] += f"。{_timeout_next_action(elapsed, running)}"
        else:
            response["next_action"] = _timeout_next_action(elapsed, running)
        session_listing.add_activity_summary(response, _activity_summary(running.values()))
        awaiting = self.awaiting_replies(ordered_ids)
        print(
            "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in (response, *awaiting)), flush=True
        )
        _LOG.info("wait_return reason=timeout session_id=%s", selected or "none")
        return WaitExit.TIMEOUT

    def running_sessions(
        self,
        ordered_ids: Iterable[str],
        sessions: Mapping[str, dict[str, Any]] | None = None,
    ) -> dict[str, RunningSession]:
        ordered_ids = tuple(ordered_ids)
        if sessions is None:
            sessions = status_reader.load_root(
                self.root_session_id, self.state_root, reconcile_registry=False, agents=ordered_ids
            ).sessions
        transferred: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        running = {}
        for session_id in ordered_ids:
            if (grant := delegation_ownership.lookup(session_id, self.state_root)) is not None:
                if grant.owner != self.recipient:
                    continue
                origin = (grant.source_root, grant.source_writer)
                if origin not in transferred:
                    transferred[origin] = status_reader.load_root(
                        grant.source_root,
                        self.state_root,
                        reconcile_registry=False,
                        owner_status_file=grant.source_writer,
                        agents=ordered_ids,
                    ).sessions
                session = transferred[origin].get(session_id)
            else:
                session = sessions.get(session_id)
            if (
                session
                and _is_running(session)
                and not status_reader.registry_end_status(session_id, session.get("turn_seq"), state_root=self.state_root)
            ):
                running[session_id] = session
        return running

    def collect(
        self,
        ordered_ids: list[str],
        current_origins: dict[str, set[str]],
        transferred: dict[str, delegation_ownership.Transfer],
        deadline: float,
    ) -> int | None:
        snapshots: dict[str, wait_journal.Snapshot] = {}

        def announced(root: str) -> wait_journal.Snapshot:
            if root not in snapshots:
                snapshots[root] = wait_journal.read(wait_journal.journal_path(root, self.state_root))
            return snapshots[root]

        listings: dict[str, set[str] | None] = {}

        def queued_in(root: str) -> set[str] | None:
            if root not in listings:
                listings[root] = wait_origins.queued_session_ids(root, self.state_root)
            return listings[root]

        elsewhere: list[set[str] | None] = []

        def queued_elsewhere() -> set[str] | None:
            if not elsewhere:
                union: set[str] | None = set()
                for root in shared_layout.list_root_session_ids(self.state_root):
                    if root != self.root_session_id:
                        found = queued_in(root)
                        union = None if found is None or union is None else union | found
                elsewhere.append(union)
            return elsewhere[0]

        status_paths = shared_layout.list_status_files(self.root_session_id, self.state_root)
        retry_status = wait_status.WaitRetryStatus(status_paths)
        owners = status_reader.load_root(
            self.root_session_id, self.state_root, reconcile_registry=False, agents=ordered_ids
        ).sessions
        stranded_roots: list[str] | None = None
        body_writer = wait_output.BodyFileWriter()
        collected: list[_Collected] = []
        read_failure: str | None = None
        for session_id in ordered_ids:
            grant = transferred.get(session_id)
            queue_root, queue_writer = (
                (grant.source_root, grant.source_writer) if grant is not None else (self.root_session_id, self.writer)
            )
            if not (
                _may_contain(queued_in(queue_root), session_id)
                or (grant is None and _may_contain(queued_elsewhere(), session_id))
                or wait_status.unnotified_api_retry(retry_status.find(session_id), announced(queue_root)) is not None
                or wait_status.unnotified_usage_limit(retry_status.find(session_id), announced(queue_root)) is not None
            ):
                continue
            if not wait_origins.may_collect(session_id, self.recipient, self.state_root):
                continue
            projection = owners.get(session_id, {})
            result_only = grant is None and projection.get("owner_status_file") not in {None, self.writer}
            if result_only and not (
                self.recipient == self.root_session_id
                and "result" in current_origins.get(session_id, set())
                and {self.writer, projection["owner_status_file"]} == {"root.json", f"{self.recipient}.json"}
                and projection.get("host_session_id") == (self.recipient if self.writer == "root.json" else None)
            ):
                continue
            if grant is None and not result_only and stranded_roots is None:
                stranded_roots = owner_lost.stranded_roots_with_pending(self.root_session_id, self.state_root)
            registry_resolved = "status" not in current_origins.get(session_id, set())
            seen = announced(queue_root)
            try:
                queued, read_error = self._oldest_unannounced_result(
                    session_id,
                    queue_root,
                    queue_writer,
                    seen,
                    stranded_roots if grant is None and registry_resolved and not result_only else None,
                    deadline,
                )
            except retained_results.Busy:
                _LOG.info("wait_result_lock_busy session_id=%s", session_id)
                continue
            if read_error is not None:
                read_failure = f"終了時の結果ファイルを読めません（{session_id}）: {read_error}\n本文は未配送です。"
                break
            if result_only and queued is None:
                continue
            pending = (
                []
                if result_only
                else notice_inbox.read_notices(
                    queue_root,
                    session_id,
                    self.state_root,
                    recipient_session_id=self.recipient,
                    owner_status_file=queue_writer,
                )
            )
            if grant is None and not result_only:
                pending.extend(
                    owner_lost.read_stranded_notices(
                        session_id,
                        self.root_session_id,
                        self.state_root,
                        recipient_session_id=self.recipient,
                        roots=stranded_roots,
                    )
                )
            fresh: list[notice_inbox.PendingNotice] = []
            for notice in pending:
                if wait_status.notice_key(session_id, notice_inbox.wait_notice(notice)) in seen:
                    notice_inbox.consume_notices([notice])
                else:
                    fresh.append(notice)
            notices = [notice_inbox.wait_notice(notice) for notice in fresh]
            notice_keys = [wait_status.notice_key(session_id, notice) for notice in notices]
            if queued is not None:
                payload, end, retired = dict(queued.payload), queued.end, queued
                row = self.result_row(
                    session_id,
                    retained_results.project_retained_result(payload, self.state_root),
                    notices,
                    end,
                    body_writer,
                    status_paths,
                )
                if isinstance(row, int):
                    return row
                collected.append(
                    _Collected(queue_root, [wait_journal.end_key(session_id, end), *notice_keys], row, retired, fresh)
                )
                continue
            if notices:
                response = wait_status.running_response(
                    session_id, wait_status.session_output_activity(status_paths, session_id)
                )
                ended = session_registry.resolve(session_id, state_root=self.state_root)
                if ended.phase in session_registry.END_PHASES and ended.resume_info is not None:
                    response: dict[str, Any] = {"session_id": session_id, "status": ended.resume_info.status}
                wait_status.add_session_label(response, status_paths, session_id)
                response["notices"] = notices
                _write_notice_body(response, body_writer, session_id, notices)
                response["next_action"] = wait_output.notice_next_action(response.get("label"), self.recipient)
                collected.append(_Collected(queue_root, notice_keys, response, None, fresh))
            elif (seconds := wait_status.unnotified_api_retry(retry_status.find(session_id), seen)) is not None:
                first_at, retry_seconds = seconds
                response = wait_status.running_response(
                    session_id, wait_status.session_output_activity(status_paths, session_id)
                )
                wait_status.add_session_label(response, status_paths, session_id)
                response["next_action"] = wait_output.api_retry_next_action(retry_seconds)
                collected.append(_Collected(queue_root, [f"api-retry:{session_id}:{first_at}"], response, None, []))
            elif (held := wait_status.unnotified_usage_limit(retry_status.find(session_id), seen)) is not None:
                response = wait_status.running_response(
                    session_id, wait_status.session_output_activity(status_paths, session_id)
                )
                wait_status.add_session_label(response, status_paths, session_id)
                response["usage_limit"] = {"limit_type": held["limit_type"], "resets_at": held["resets_at"]}
                response["next_action"] = wait_output.usage_limit_next_action(held["limit_type"], held["resets_at"])
                collected.append(_Collected(queue_root, [held["key"]], response, None, []))
        if collected and (outcome := self.announce(collected, ordered_ids, deadline, owners)) is not None:
            return outcome
        if read_failure is not None:
            return fail(read_failure, WaitExit.RESULT_UNREADABLE, next_action=_READ_FAILURE_NEXT_ACTION)
        return None

    def _oldest_unannounced_result(
        self,
        session_id: str,
        queue_root: str,
        queue_writer: str,
        announced: wait_journal.Snapshot,
        stranded_roots: list[str] | None,
        deadline: float,
    ) -> tuple[retained_results.Queued | None, str | None]:
        while True:
            queued, error = retained_results.peek_result(
                queue_root, session_id, queue_writer, state_root=self.state_root, deadline=deadline
            )
            if queued is None and error is None and stranded_roots is not None:
                queued, error = owner_lost.peek_stranded_result(
                    session_id, self.root_session_id, state_root=self.state_root, roots=stranded_roots, deadline=deadline
                )
            if queued is None or wait_journal.end_key(session_id, queued.end) not in announced:
                return queued, error
            if (error := retained_results.retire_result(queued, collector="atk-agents-wait", deadline=deadline)) is not None:
                return None, error

    def result_row(
        self,
        session_id: str,
        result: dict[str, Any],
        notices: list[dict[str, str]],
        end: tuple[int, str] | None,
        body_writer: wait_output.BodyFileWriter,
        status_paths: list[pathlib.Path],
    ) -> dict[str, Any] | int:
        result["session_id"] = session_id
        if end is not None:
            result["turn_seq"] = end[0]
        if isinstance(body := result.get("agent_message"), str):
            try:
                result["agent_message_path"] = str(body_writer.write(session_id, body))
            except (_managed_temp.ManagedTempError, OSError) as error:
                return fail(
                    f"結果本文のファイルを書けません: session_id={session_id}: {error}",
                    WaitExit.BODY_FILE_UNWRITABLE,
                    next_action=_BODY_FILE_NEXT_ACTION,
                    session_id=session_id,
                )
        if notices:
            result["notices"] = notices
            _write_notice_body(result, body_writer, session_id, notices)
        result = result_projection.concise_review_receipt(
            wait_output.with_result_next_action(result, self.state_root), self.recipient
        )
        seconds = continuation_wait.continuation_wait_seconds(session_id, state_root=self.state_root)
        if seconds is not None:
            result = result_projection.append_result_next_action(result, continuation_wait.continuation_action(seconds))
        if "label" not in result:
            wait_status.add_session_label(result, status_paths, session_id)
        return result

    def announce(
        self,
        collected: list[_Collected],
        ordered_ids: list[str],
        deadline: float,
        sessions: Mapping[str, dict[str, Any]],
    ) -> int | None:
        delivered: list[tuple[_Collected, dict[str, Any], pathlib.Path, int]] = []
        settled: list[_Collected] = []
        with ExitStack() as locks:
            writers: dict[str, wait_journal.Writer] = {}
            for root in sorted({item.root for item in collected}):
                try:
                    path = locks.enter_context(wait_journal.locked(root, self.state_root, deadline=deadline))
                except wait_journal.Busy:
                    _LOG.info("wait_journal_lock_busy root=%s", root)
                    continue
                writers[root] = wait_journal.Writer(path)
            fresh: list[_Collected] = []
            for item in collected:
                if (writer := writers.get(item.root)) is None:
                    continue
                if writer.announced(item.keys):
                    settled.append(item)
                elif wait_origins.may_collect(item.row["session_id"], self.recipient, self.state_root):
                    fresh.append(item)
            if fresh:
                rows = [item.row for item in fresh]
                self._add_first_review_reply_actions(rows, [writers[item.root].path for item in fresh])
                reminders = self.awaiting_replies(ordered_ids)
                everything = [*rows, *map(dict, reminders)]
                for item, row in zip(fresh, everything[: len(rows)], strict=True):
                    writer = writers[item.root]
                    delivered.append(
                        (item, row, writer.path, writer.add(item.keys, self._journal_row(row), recipient=self.recipient))
                    )
                ended_ids = {row["session_id"] for row in rows if row.get("status") in state.TERMINAL_STATUSES}
                running = self.running_sessions((key for key in ordered_ids if key not in ended_ids), sessions)
                session_listing.add_activity_summary(everything[0], _activity_summary(running.values()))
                wait_output.print_rows(everything)
                for writer in writers.values():
                    writer.flush()
        for item in [*settled, *(entry[0] for entry in delivered)]:
            if item.result is not None:
                try:
                    retained_results.retire_result(item.result, collector="atk-agents-wait", deadline=deadline)
                except retained_results.Busy:
                    _LOG.info("wait_retire_lock_busy session_id=%s", item.result.session_id)
            notice_inbox.consume_notices(item.notices)
        for _item, row, _path, _seq in delivered:
            if row.get("status") in state.TERMINAL_STATUSES:
                wait_targets.release_wait_target(self.root_session_id, self.writer, row["session_id"], self.state_root)
        if not delivered:
            return None
        _LOG.info(
            "wait_return reason=collected count=%d session_ids=%s %s records=%s",
            len(delivered),
            ",".join(str(row.get("session_id")) for _item, row, _path, _seq in delivered),
            self.diagnostic,
            ";".join(f"{item.root}#{seq}:{','.join(item.keys)}" for item, _, _, seq in delivered),
        )
        return WaitExit.COLLECTED

    def _journal_row(self, row: Mapping[str, Any]) -> JournalRow:
        recorded: JournalRow = {"session_id": row["session_id"]}
        if "status" in row:
            recorded["status"] = row["status"]
        if "turn_seq" in row:
            recorded["turn_seq"] = row["turn_seq"]
        if "agent_message_path" in row:
            recorded["agent_message_path"] = row["agent_message_path"]
        if "notice_path" in row:
            recorded["notice_path"] = row["notice_path"]
        if "next_action" in row:
            recorded["next_action"] = row["next_action"]
        if row.get("status") == "failed" and (judgement := quota_failure.public_judgement(row.get("error"))) is not None:
            recorded[quota_failure.JOURNAL_KEY] = judgement
        if row.get("status") == "failed" and (diagnostic := delivery_diagnostic.from_error(row.get("error"))) is not None:
            recorded[delivery_diagnostic.JOURNAL_KEY] = diagnostic
        if any(isinstance(notice, dict) and notice.get("undelivered") for notice in row.get("notices") or ()):
            recorded["undelivered_reply"] = True
        return recorded

    def _add_first_review_reply_actions(self, rows: list[dict[str, Any]], journals: list[pathlib.Path]) -> None:
        for index, (result, journal) in enumerate(zip(rows, journals, strict=True)):
            turn = result.get("turn_seq")
            label = result.get("label")
            if (
                not isinstance(turn, int)
                or turn <= 1
                or result.get("status") != "completed"
                or result_projection.is_finalized_wait_statement(result)
                or not isinstance(label, str)
                or not label.endswith(result_projection.REVIEW_LABEL_SUFFIX)
                or label.endswith("reader-fit-review")
            ):
                continue
            info = session_registry.resolve(result["session_id"], state_root=self.state_root).resume_info
            if info is None or info.launch_kind not in {"delegate", "explore"} or info.launch_info.task_role:
                continue
            previous = wait_journal.previous_completed_body(journal, result["session_id"], turn)
            if previous is None:
                continue
            rows[index] = result_projection.append_result_next_action(
                result,
                f"同じレビュー担当の前回の返却（本文: {previous}）を受領済みで、今回はその後の返却である。"
                "前回と今回の指摘を原因と害で対応付け、`agent-basics:reviewee-standards/SKILL.md`「方式見直しと再レビュー」の条件に当たるかを判定してから"
                "修正を依頼する。この行は、論点の再発や再レビューの要否を判定したものではない。",
            )


def _write_notice_body(
    row: dict[str, Any], body_writer: wait_output.BodyFileWriter, session_id: str, notices: list[dict[str, str]]
) -> None:
    text = "\n\n".join(notice["body"] for notice in notices if isinstance(notice.get("body"), str))
    try:
        row["notice_path"] = str(body_writer.write(f"{session_id}.notices", text))
    except _managed_temp.ManagedTempError, OSError:
        return
