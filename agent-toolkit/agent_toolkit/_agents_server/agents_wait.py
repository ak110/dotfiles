"""`atk agents wait`: 保持する委譲先の終了と通知を、未案内の新着が届くまで待って案内する。  pyfltr: allow-comment

未案内の終了と通知は委譲元の経路の結果ファイルと通知ファイル（待ち行列）にあり、案内済みの鍵は待ち行列のrootごとの記録（`wait_journal`）にある。
待機は待ち行列にあって記録に鍵のないものを新着とし、記録のロックの下で所有を確かめて出力してから鍵を追記し、原本を待ち行列から消す。
配送は失わないこと（at-least-once）を保証し、出力の後・追記の前に止まった場合に限り次の待機が同じ行を再び案内する。
"""

from __future__ import annotations

import dataclasses
import hashlib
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
    wait_body_observation,
    wait_journal,
    wait_origins,
    wait_output,
    wait_status,
    wait_summary,
    wait_targets,
)
from agent_toolkit._agents_server.wait_exit import WaitExit
from agent_toolkit._atk import managed_temp as _managed_temp
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common import (
    agents_db,
    delegated_session,
    delivery_diagnostic,
    quota_failure,
    service_distribution,
    session_registry,
    status_reader,
)
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.next_action import ActionableError, recover_from_failure, report_failure
from agent_toolkit._common.wait_schedule import get_cli_wait_timeout
lazy from agent_toolkit._agents_server import agents_wait_changes

_LOG = logging.getLogger("agent-toolkit.agents-server.wait")
_POLL_SCHEDULE = ((30.0, 1.0), (120.0, 2.0))
_POLL_MAX_SECONDS = 5.0
_LOCK_WAIT_SECONDS = 0.5
"""1回の確認で結果と記録のロックを待つ上限。取れないものは次の確認へ回す。  pyfltr: allow-comment"""

_VACANCY_SECONDS = 10.0
"""満員で断られた会話が、空いたかを確かめる間隔。1回ごとに全会話の状態を数えるため、結果の確認より長くする。

pyfltr: allow-comment
"""
_VACANCY_NEXT_ACTION = (
    "満員で断られていた担当を始められる。その時に一番始めたい仕事を頼む。先に他の会話が始めて断られたら、もう一度待つ"
)
_STILL_FULL_NEXT_ACTION = "満員で断られた起動は、まだ始められない。同じ`atk agents wait`を再発行し、空きを待つ"


def _poll_seconds(elapsed: float) -> float:
    """待機の開始からの経過秒に応じた次の確認までの秒数を返す。

    待機の1周は状態投影と待ち行列を読み直し、案内しうる原本がある対象だけを所有・登録簿と照合する。
    オーケストレーターと各レーンが常に1本ずつ待機するため、待機が長引くほど周期を延ばして合計の負荷を抑える。
    結果の受け取りの遅れは最大でも最長の周期にとどまる。 pyfltr: allow-comment
    """
    for until, seconds in _POLL_SCHEDULE:
        if elapsed < until:
            return seconds
    return _POLL_MAX_SECONDS


# 次の操作の文面。待機の結果を受け取った主体が、再待機・調査・巻き取りのどれへ進むかを応答だけで決められるようにする。
_READ_FAILURE_NEXT_ACTION = recover_from_failure(
    component="待機結果の読取",
    evidence="診断と結果ファイル",
    first_step="MCPの`show`で対象とファイルの権限・内容を確認してください",
    retry="結果を読み取れる状態に戻してから`atk agents wait`を再実行してください",
)
_ABSENT_TARGETS_NEXT_ACTION = "委譲先を起動してから`atk agents wait`を実行してください。"
_IDENTITY_NEXT_ACTION = (
    "MCPの`list`を1回呼び出し、応答の`root_session_id`を`atk agents wait --root-session-id <値>`へ渡して再実行してください。"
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
    """待機上限で戻ったときの次の操作を返す。  pyfltr: allow-comment

    再発行だけを案内すると、待つ側が見込みを超えた担当の中身を確かめないまま待ち続けるため、比べる材料として開始からの経過を添える。
    """
    known = [f"{session_id} {seconds}秒" for session_id, seconds in elapsed.items() if seconds is not None]
    since_start = f"担当の開始からの経過（{'、'.join(known)}）" if known else "担当の開始からの経過"
    return (
        f"{since_start}を見込みと比べ、見込みを超えていれば成果物の側（commit、CIのrun、出力ファイル）を観測して"
        "進め方を確かめてから、同じ`atk agents wait`を再発行する"
    )


class SavedBodyReceipt(TypedDict):
    recipient: str
    sha256: str


class JournalRow(TypedDict):
    session_id: str
    status: NotRequired[object]
    turn_seq: NotRequired[int]
    agent_message_path: NotRequired[str]
    notice_path: NotRequired[str]
    next_action: NotRequired[str]
    quota_failure: NotRequired[quota_failure.PublicFailure | quota_failure.Authentication]
    delivery_diagnostic: NotRequired[delivery_diagnostic.DeliveryDiagnostic]
    saved_body_receipt: NotRequired[SavedBodyReceipt]
    notice_wis: NotRequired[list[str]]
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
    report_failure(message, next_action=next_action)
    return code


def wait_for_result(
    *,
    environment: Mapping[str, str] | None = None,
    state_root: pathlib.Path | None = None,
    root_session_id: str | None = None,
    deadline: float | None = None,
) -> int:
    """保持する委譲先の未案内の終了と通知を、新着が届くまで待って全件案内する。  pyfltr: allow-comment

    回収できたものは1件1行で出力する。出力した行の鍵は記録へ追記し、記録済みの終了と通知は再び案内しない。
    対象は、自身の書込主体の状態ファイルへ載るsession、終了時の結果ファイルが残るsession、待機対象の登録簿にあるsession、
    移譲で引き取ったsessionである。
    満員で起動を断られた会話では、担当を始められる空きも待ち、空いたら`status: vacancy`の行を書いて終わる。
    対象が0件で空きも待っていなければ、待機しても新着が生じないため、標準エラーへ理由を書いて終了コード10で終わる。
    待機上限までに新着がなければ`status: running`の行を書いて終了コード3で終わる。
    `deadline`（`time.monotonic`の時刻）を渡すと、先行する待機のロックの取得と待機の両方をその時刻で打ち切る。
    """
    logging_config.configure_logging()
    env = os.environ if environment is None else environment
    root_resolution = None if root_session_id is not None else shared_roots.resolve_conversation_root(env, state_root)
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
        recipient=(
            delegated_session.current_conversation_session_id(env)
            or env.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")
            or (identity.root_session_id if not identity.root_session_id.startswith(shared_roots.PROCESS_ROOT_PREFIX) else None)
        ),
        state_root=state_root,
        scope=env.get(service_distribution.SCOPE_ENV),
        runner_agent=env.get(agents_db.AGENT_ENV),
    )
    released_interruptions: list[wait_summary.InterruptedTarget] = []
    resolving = time.perf_counter()
    origins, _transferred, target_error = route.origins(released_interruptions)
    if target_error is not None:
        message, code, next_action = target_error
        return fail(message, code, next_action=next_action)
    ordered_ids = sorted(origins)
    own_sessions = wait_status.read_sessions(route.own_status_path)
    if (
        not ordered_ids
        and not route.runner_targets()
        and (not route.own_status_path.exists() or own_sessions is not None)
        and not route.refused()
    ):
        if (
            root_resolution is not None
            and root_resolution.root_session_id == route.root_session_id
            and not root_resolution.mapping_confirmed
        ):
            reason, next_action = shared_roots.unconfirmed_root_recovery(root_resolution, "atk agents wait")
            return fail(reason, WaitExit.ROOT_UNRESOLVED, next_action=next_action)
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
        while True:
            try:
                acquire_lock(lock_file, blocking=False)
                break
            except OSError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return fail(
                        f"同じ宛先の先行する待機が待機期限まで続いています: owner={route.writer}, "
                        f"targets={','.join(ordered_ids) or 'none'}",
                        WaitExit.PRECEDING_WAIT,
                        next_action=_preceding_wait_next_action(wait_journal.journal_path(route.root_session_id, state_root)),
                    )
                _LOG.info("wait_lock_failed owner=%s", route.writer)
                time.sleep(min(1.0, remaining))
        try:
            wait_targets.retain_wait_targets(route.root_session_id, route.writer, ordered_ids, state_root)
            wakeup = resources.enter_context(route.observe(ordered_ids)) if deadline > started else None
            return route.wait(ordered_ids, released_interruptions, wakeup, started=started, deadline=deadline)
        finally:
            release_lock(lock_file)


def _may_contain(identifiers: set[str] | None, session_id: str) -> bool:
    return identifiers is None or session_id in identifiers


@dataclasses.dataclass(frozen=True)
class _Collected:
    """案内する1行と、記録の後に待ち行列から消す原本。

    `root`は原本の待ち行列のrootで、鍵をその記録へ置く。  pyfltr: allow-comment
    """

    root: str
    keys: list[str]
    row: dict[str, Any]
    result: retained_results.Queued | None
    notices: list[notice_inbox.PendingNotice]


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
    ) -> None:
        self.root_session_id = root_session_id
        self.scope = scope
        self.writer = writer
        self.recipient = recipient
        self.runner_agent = runner_agent
        self.asker = runner_agent or recipient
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

    def runner_result_row(
        self, session_id: str, payload: dict[str, Any], notices: list[dict[str, str]]
    ) -> dict[str, Any] | int:
        end = payload["turn_seq"], payload["finalized_at"]
        result = retained_results.project_retained_result(payload, self.state_root)
        row = self.result_row(session_id, result, notices, end, wait_output.BodyFileWriter(), [])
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
        awaiting = [dict(row) for row in continuation_wait.continuation_notices(self.recipient, set(), self.state_root)]
        if awaiting:
            print("\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in awaiting), flush=True)
        message = f"待機対象の登録が0件で、保持中のsessionも0件です: owner={self.writer}"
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
        started: float,
        deadline: float,
    ) -> int:
        registry_directory = session_registry.registry_directory(self.state_root)
        runner_seen = False
        while True:
            if wakeup is not None:
                wakeup.clear()
            current_origins, transferred, target_error = self.origins(released_interruptions)
            if target_error is not None:
                message, code, next_action = target_error
                return fail(message, code, next_action=next_action)
            # 待機中の対象不在は、全対象の登録簿が終了を示す場合だけ確定する。
            # 状態投影の消失と登録簿の不在は待機開始後にsessionを喪失した根拠にならないため、その場合は待機上限まで待つ。
            runner_ids = self.runner_targets()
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
            # 一つのロックの競合で他のsession・rootの案内を待機上限まで止めない。  # pyfltr: allow-comment
            lock_deadline = min(deadline, time.monotonic() + _LOCK_WAIT_SECONDS)
            delivered = runner_wait.collect(runner_ids, self.runner_result_row, self.record_runner_rows, self.state_root)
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
                return self.timeout([*ordered_ids, *runner_ids])
            poll_delay = _poll_seconds(now - started)
            if wakeup is None:
                time.sleep(min(poll_delay, remaining))
            # 状態投影だけの変化、所有プロセスの終了、旧世代での変更は期限付きの再照合で回収する。  # pyfltr: allow-comment
            # runnerの担当の終わりはファイルの変更として届かないため、短い周期で確かめる。  # pyfltr: allow-comment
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
        # runnerの担当の行は、状態ファイルでなくDBにある。  # pyfltr: allow-comment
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
        awaiting = continuation_wait.continuation_notices(self.recipient, set(ordered_ids), self.state_root)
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
        if sessions is None:
            sessions = status_reader.load_root(self.root_session_id, self.state_root, reconcile_registry=False).sessions
        transferred: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        running = {}
        for session_id in ordered_ids:
            if (grant := delegation_ownership.lookup(session_id, self.state_root)) is not None:
                if grant.owner != self.recipient:
                    continue
                origin = (grant.source_root, grant.source_writer)
                if origin not in transferred:
                    transferred[origin] = status_reader.load_root(
                        grant.source_root, self.state_root, reconcile_registry=False, owner_status_file=grant.source_writer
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
        """未案内の終了と通知を待ち行列に置いたまま読み、待ち行列のrootの記録に鍵のないものを案内する。  pyfltr: allow-comment

        記録に鍵がある原本は、前回の待機が記録の後・削除の前に止まった残りであり、案内せずに消す。
        期限までにロックを取れない待ち行列は、原本を残して次の確認へ回す。
        """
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
            # 所有者を失ったrootも登録簿が記録する起動時のrootも、自身以外のrootに含まれる。  # pyfltr: allow-comment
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
        owners = status_reader.load_root(self.root_session_id, self.state_root, reconcile_registry=False).sessions
        stranded_roots: list[str] | None = None
        body_writer = wait_output.BodyFileWriter()
        collected: list[_Collected] = []
        read_failure: str | None = None
        for session_id in ordered_ids:
            grant = transferred.get(session_id)
            queue_root, queue_writer = (
                (grant.source_root, grant.source_writer) if grant is not None else (self.root_session_id, self.writer)
            )
            # 無変化の周回の仕事を対象数に比例させないため、所有・登録簿・所有プロセスの照合は、  # pyfltr: allow-comment
            # 待ち行列・APIの再試行のどれかに項目がある対象に限る。  # pyfltr: allow-comment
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
            # 同じ会話の投影先だけが替わっても、結果は保存時の書込主体でしか読めない。  # pyfltr: allow-comment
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
            # 移譲は待ち行列の場所を変えないため、前任が何代前でも案内済みの鍵は同じrootの記録にある。  # pyfltr: allow-comment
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
                # 終了を案内済みの担当の遅れた通知は、終了statusのまま届ける。  # pyfltr: allow-comment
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
        """待ち行列で最古の未案内の結果を返す。記録済みの結果は消して次を読む。  pyfltr: allow-comment"""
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
            # 書込に失敗した場合は案内せずに終え、取り出し中の原本を残して次の待機で案内する。  # pyfltr: allow-comment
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
        """rootごとの記録のロックの下で、所有を確かめて未案内の行を出力してから鍵を記録し、原本を消す。  pyfltr: allow-comment

        出力を記録より先にするため、出力の後・記録の前に止まった項目は次の待機が案内し直す（重複はこの場合に限る）。
        読んだ後に移譲された子の項目は案内せず、原本を後任の待機に残す。
        `deadline`までにロックを取れないrootの項目は案内せず、原本を次の確認へ残す。取れたrootの項目はこの回で案内する。
        案内する行がなければ`None`を返して待機を続ける。
        """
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
                reminders = continuation_wait.continuation_notices(self.recipient, set(ordered_ids), self.state_root)
                everything = [*rows, *map(dict, reminders)]
                for item, row in zip(fresh, everything[: len(rows)], strict=True):
                    writer = writers[item.root]
                    delivered.append(
                        (item, row, writer.path, writer.add(item.keys, self._journal_row(row), recipient=self.recipient))
                    )
                # 標準出力は自動保存を経ずに呼び出し元へ届く。書けた後にだけ記録する。  # pyfltr: allow-comment
                ended_ids = {row["session_id"] for row in rows if row.get("status") in state.TERMINAL_STATUSES}
                running = self.running_sessions((key for key in ordered_ids if key not in ended_ids), sessions)
                session_listing.add_activity_summary(everything[0], _activity_summary(running.values()))
                wait_output.print_rows(everything)
                for writer in writers.values():
                    writer.flush()
        wait_body_observation.remember_delivery(
            self.recipient,
            {
                row["session_id"]: (path, seq, row["turn_seq"])
                for _item, row, path, seq in delivered
                if row.get("status") in state.TERMINAL_STATUSES and isinstance(row.get("turn_seq"), int)
            },
        )
        # 記録の後に原本を消す。ここで止まっても、次の待機は記録の鍵を見て削除だけを行う。  # pyfltr: allow-comment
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
        """記録へ置く最小の参照。本文と通知の内容は置かず、書き出したファイルの所在だけを置く。

        `next_action`は、待機記録を読んで担当の終了を伝えるprocess-loopのスーパーバイザーが、
        `atk agents wait`の呼び出し元と同じ次の操作をオーケストレーターへ届けるために置く。
        `quota_failure`は利用上限・残高不足・認証による失敗の判定（本文を含まない）で、登録簿に`error`が残らない会話でも、
        スーパーバイザーがオーケストレーターの失敗を失敗に数えるか決めるために置く。
        `delivery_diagnostic`は、本文が空の失敗でもオーケストレーターが追送の再送を判断できるように置く。  pyfltr: allow-comment
        """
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
        if self.recipient and isinstance(body := row.get("agent_message"), str) and "agent_message_path" in row:
            recorded[wait_journal.SAVED_BODY_RECEIPT_KEY] = {
                "recipient": self.recipient,
                "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            }
        session_id = row.get("session_id")
        names = sorted(
            {
                name
                for notice in row.get("notices") or ()
                if isinstance(notice, dict) and isinstance(notice.get("body"), str) and isinstance(session_id, str)
                for name in wait_journal.assignment_wis(wait_journal.assignment_notice_body(session_id, notice["body"]))
            }
        )
        if names:
            recorded[wait_journal.NOTICE_WIS_KEY] = names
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
    """通知の本文をファイルへ書き、所在を`notice_path`に置く。  pyfltr: allow-comment

    待機記録から担当の通知を読むprocess-loopのスーパーバイザーが、本文をオーケストレーターへ届けるために置く。
    書けないときは所在を置かずに案内を続ける（通知そのものは出力の`notices`で届く）。
    """
    text = "\n\n".join(notice["body"] for notice in notices if isinstance(notice.get("body"), str))
    try:
        row["notice_path"] = str(body_writer.write(f"{session_id}.notices", text))
    except _managed_temp.ManagedTempError, OSError:
        return
