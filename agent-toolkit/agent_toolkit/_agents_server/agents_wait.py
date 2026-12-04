from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import sys
import time
import uuid
from collections.abc import Mapping
from contextlib import ExitStack
from typing import Any, Literal

from agent_toolkit._agents_server import (
    continuation_wait,
    delegation_ownership,
    handoff_next_action,
    handoff_wait,
    logging_config,
    notice_inbox,
    owner_lost,
    result_projection,
    resume_waits,
    retained_results,
    session_handoff,
    shared_layout,
    shared_roots,
    state,
    wait_delivery,
    wait_run,
    wait_summary,
    wait_targets,
)
from agent_toolkit._agents_server.tool_descriptions import HANDOFF_MODEL_INPUTS
from agent_toolkit._agents_server.wait_delivery import (
    PRECEDING_WAIT_NEXT_ACTION as _PRECEDING_WAIT_NEXT_ACTION,
)
from agent_toolkit._agents_server.wait_delivery import (
    SAVED_RESULT_NEXT_ACTION as _SAVED_RESULT_NEXT_ACTION,
)
from agent_toolkit._agents_server.wait_delivery import BodyFileWriter as _BodyFileWriter
from agent_toolkit._agents_server.wait_delivery import WaitStateReadError as _WaitStateReadError
from agent_toolkit._agents_server.wait_delivery import fail as _fail
from agent_toolkit._agents_server.wait_delivery import public_wait_response as _public_wait_response
from agent_toolkit._agents_server.wait_delivery import read_run as _read_run
from agent_toolkit._agents_server.wait_delivery import saved_wait_recovery as _saved_wait_recovery
from agent_toolkit._atk import managed_temp as _managed_temp
from agent_toolkit._atk.environment import is_agent_environment, is_human_terminal
from agent_toolkit._atk.wi import process_loop_log, process_loop_schedule
from agent_toolkit._common import delegated_session, session_registry, status_reader
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.next_action import ActionableError, recover_from_failure, with_next_action
from agent_toolkit._common.wait_schedule import get_cli_wait_timeout
lazy from agent_toolkit._agents_server import agents_wait_changes

_LOG = logging.getLogger("agent-toolkit.agents-server.wait")
_POLL_SCHEDULE = ((30.0, 1.0), (120.0, 2.0))
_POLL_MAX_SECONDS = 5.0


def _poll_seconds(elapsed: float) -> float:
    """待機の開始からの経過秒に応じた次の確認までの秒数を返す。

    待機の1周は全sessionの状態・通知・所有者の生存を読み直し、数十〜数百ミリ秒のCPUを使う。
    統括と各レーンが常に1本ずつ待機するため、待機が長引くほど周期を延ばして合計の負荷を抑える。
    結果の受け取りの遅れは最大でも最長の周期にとどまる。 pyfltr: allow-comment
    """
    for until, seconds in _POLL_SCHEDULE:
        if elapsed < until:
            return seconds
    return _POLL_MAX_SECONDS


# 次の操作の文面。待機の結果を受け取った主体が、再待機・調査・巻き取りのどれへ進むかを応答だけで決められるようにする。
_RERUN_WAIT_NEXT_ACTION = "`atk agents wait`を再実行して待機を続ける"
_NOTICE_NEXT_ACTION = "`notices`の通知を読んで対処し、終了を待つ場合は`atk agents wait`を再実行する"
_HISTORY_NEXT_ACTION = "`handoff_history_path`の履歴を読み、未回収の終了を待つ場合は`atk agents wait`を再実行する"


def _api_retry_next_action(seconds: int) -> str:
    return (
        f"委譲先のAPI再試行が{seconds}秒続き、出力が止まっている。"
        "`show`で`api_error`と活動を確かめ、回復しなければ`kill`で止めてから`start`の`handoff_from`で後任を起動する。"
        + HANDOFF_MODEL_INPUTS
        + "待つ場合は`atk agents wait`を再実行する（同じ再試行は再通知しない）"
    )


def _notice_next_action(label: object) -> str:
    if not isinstance(label, str) or not label.endswith(result_projection.REVIEW_LABEL_SUFFIX):
        return _NOTICE_NEXT_ACTION
    receipt = (
        "`agent-toolkit:delegate/roles/reader-fit-review.parent.md`「受領」"
        if label.endswith("reader-fit-review")
        else "`agent-basics:review-standards/references/reviewee.md`"
    )
    return (
        f"{_NOTICE_NEXT_ACTION}\n通知が指摘を含む場合は、採否を確定する前に`agent-basics:review-standards`を起動し、"
        f"{receipt}に従って採否と修正を確定する"
    )


_BROKEN_STATE_NEXT_ACTION = recover_from_failure(
    component="待機状態",
    evidence="待機の診断と保存状態",
    first_step="MCPの`list`で保持状態を確かめてください",
    retry="状態を回復し、対象を確認できてから待機を再実行してください",
)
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
_FAILED_RESULT_NEXT_ACTION = (
    "`agent_message`と`error`で失敗の種類を確かめる。作業を続けられる失敗なら同じsessionへ`send_message`で継続し、"
    "継続できなければ作業を巻き取る"
)
_INTERRUPTED_RESULT_NEXT_ACTION = "中断を要求していない場合は同じsessionへ`send_message`で継続するか、作業を巻き取る"
_PROCESS_LOOP_SIGNAL_NEXT_ACTION = "次にやることを読んで処置し、終了を待つ場合は`atk agents wait`を再実行する"
_BODY_FILE_NEXT_ACTION = (
    "回収した結果は退避して保持しているため、managed-tempへ書き込めない原因（容量や権限）を解消してから"
    "`atk agents wait`を再実行し、同じ結果を受け取る"
)


def _wait_run_directory(root_session_id: str, owner: str, state_root: pathlib.Path | None) -> pathlib.Path:
    return shared_layout.status_directory(root_session_id, state_root) / "wait-results" / owner


def _write_json(path: pathlib.Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n", fsync=True)


def _print_public(
    output: str, stream: str | None, *, run_path: pathlib.Path | None = None, offer_receipt: bool = False
) -> list[dict[str, Any]]:
    return wait_delivery.print_public(
        output, stream, agent_environment=is_agent_environment, run_path=run_path, offer_receipt=offer_receipt
    )


def _publish_wait_result(
    run_path: pathlib.Path,
    output: str,
    code: int,
    *,
    stream: Literal["stdout", "stderr"] = "stdout",
    continuable: bool = False,
    result_turns: dict[str, int] | None = None,
    recipient_session_id: str | None = None,
    retain_for_handoff: bool = False,
) -> int:
    return wait_delivery.publish(
        run_path,
        output,
        code,
        write_record=_write_json,
        print_output=_print_public,
        stream=stream,
        continuable=continuable,
        result_turns=result_turns,
        recipient_session_id=recipient_session_id,
        retain_for_handoff=retain_for_handoff,
    )


def _consume_wait_result(
    run_path: pathlib.Path, *, recipient_session_id: str | None = None, state_root: pathlib.Path | None = None
) -> int:
    return wait_delivery.consume(
        run_path,
        write_record=_write_json,
        print_output=_print_public,
        recipient_session_id=recipient_session_id,
        may_collect=lambda identifier: _may_collect(identifier, recipient_session_id, state_root),
    )


def _read_current(path: pathlib.Path) -> wait_run.CurrentRun | None:
    try:
        return wait_run.read_current(path)
    except (OSError, UnicodeError, ValueError) as error:
        raise _WaitStateReadError(f"待機の回復用記録を読めません: {path}: {error}") from error


def _absent_wait_result(
    owner: str, current_run_path: pathlib.Path | None, interrupted_sessions: list[dict[str, Any]] | None = None
) -> int:
    recovery = _saved_wait_recovery(current_run_path)
    message = _absent_targets_message(owner)
    if current_run_path is not None:
        message += "; 先行waitの保存結果: " + json.dumps(recovery, ensure_ascii=False)
    if interrupted_sessions:
        message += "; " + wait_summary.interrupted_targets_text(interrupted_sessions)
    next_action = _SAVED_RESULT_NEXT_ACTION if recovery["status"] == "available" else _ABSENT_TARGETS_NEXT_ACTION
    if recovery["status"] == "unreadable":
        next_action = (
            "表示したrun_pathとreasonを添えてagents_serverの開発担当へ調査を依頼する。"
            "必要な結果を不在と扱わず、既存runを保持する"
        )
    return _fail(message, 10, next_action=next_action)


def _matching_current_wait_run(run_directory: pathlib.Path, targets: list[str]) -> pathlib.Path | None:
    current = _read_current(run_directory / "current.json")
    if current is None:
        return None
    run_path = run_directory / f"{current.run_id}.json"
    run = _read_run(run_path)
    return run_path if run is not None and wait_run.reusable(run, targets) else None


def _stashed_wait_targets(run_path: pathlib.Path) -> set[str]:
    stash = run_path.with_suffix("")
    result_ids = {path.stem for path in (stash / "results").glob("*.json")}
    result_ids.update(path.stem for path in (stash / "handoff-results").glob("*.json"))
    notice_ids = {path.name.split(".", 1)[0] for path in (stash / "notices").glob("*.json")}
    return {session_id for session_id in result_ids | notice_ids if shared_layout.valid_session_id(session_id)}


def _absent_targets_message(owner_status_file: str) -> str:
    """待機対象の不在を理由とする終了の理由を返す。"""
    return f"待機対象の登録が0件で、保持中のsessionも0件です: owner={owner_status_file}"


def _with_result_next_action(result: dict[str, Any], state_root: pathlib.Path | None = None) -> dict[str, Any]:
    """委譲先が失敗または中断で終了した結果へ、受領した主体の次の操作を加える。  pyfltr: allow-comment

    後任が確定した前任の結果は、本文を保ったまま既存の後任を示し、継続や引き継ぎの案内を出さない。
    """
    result = result_projection.with_result_next_action(result, result.get("label"))
    if (successor := handoff_next_action.successor_next_action(result.get("session_id"), state_root)) is not None:
        return result_projection.append_result_next_action(result, successor)
    if (status := result.get("status")) == "failed" and not result_projection.child_completion_next_action(result):
        result = result_projection.append_result_next_action(
            result,
            session_handoff.result_next_action(result, state_root=state_root) or _FAILED_RESULT_NEXT_ACTION,
        )
    elif status == "interrupted":
        result = result_projection.append_result_next_action(result, _INTERRUPTED_RESULT_NEXT_ACTION)
    return result


def _target_origins(
    own_status_path: pathlib.Path,
    result_directory: pathlib.Path,
    root_session_id: str,
    owner_status_file: str,
    state_root: pathlib.Path | None,
    interrupted_sessions: list[dict[str, Any]] | None = None,
    *,
    recipient_session_id: str | None,
) -> tuple[dict[str, set[str]], tuple[str, int, str] | None]:
    """現行の待機対象と由来を返し、解釈不能な入力は理由・終了コード・次の操作の診断へ変換する。

    登録簿が中断と解決したため解放した待機対象は、`interrupted_sessions`へ診断参照とともに加える。
    """
    listed = _read_sessions(own_status_path)
    invalid = [session["session_id"] for session in listed or () if not shared_layout.valid_session_id(session["session_id"])]
    if invalid:
        return {}, (f"session_idの形式が不正です: {invalid[0]}", 5, _BROKEN_STATE_NEXT_ACTION)
    listed_ids = {session["session_id"] for session in listed or ()}
    result_ids = _retained_result_session_ids(result_directory, owner_status_file=owner_status_file)
    registered_ids, registry_error = wait_targets.read_wait_targets(root_session_id, owner_status_file, state_root)
    if registry_error is not None:
        return {}, (f"待機対象登録簿を読めません: {registry_error}", 9, _BROKEN_STATE_NEXT_ACTION)
    transferred = handoff_wait.transfer_targets(
        recipient_session_id,
        state_root,
        active_route=(root_session_id, owner_status_file),
        registered=registered_ids,
    )
    # 古いhookが祖先の名前空間へ登録した対象は、本来の書込主体の通知を回収する権限を与えない。
    owners = status_reader.load_root(root_session_id, state_root, reconcile_registry=False).sessions
    for session_id in registered_ids - transferred.keys():
        owner = owners.get(session_id, {}).get("owner_status_file")
        if (
            owner is not None
            and owner != owner_status_file
            or notice_inbox.recipient_matches(
                root_session_id,
                session_id,
                recipient_session_id,
                owner_status_file,
                state_root,
                observed_writer=owners,
            )
            is False
        ):
            wait_targets.release_wait_target(root_session_id, owner_status_file, session_id, state_root)
            registered_ids.remove(session_id)

    releasable = {
        session_registry.Resolution.MISSING,
        session_registry.Resolution.RELEASED,
        session_registry.Resolution.TERMINAL,
    }
    for session_id in set(registered_ids) - listed_ids - result_ids - transferred.keys():
        resolution = session_registry.resolve(session_id, state_root=state_root)
        # 委譲元のサーバーが替わると、終了時の結果は旧ルートに残る。回収するまで待機対象を解放しない。
        if (
            resolution.state in releasable
            and not owner_lost.has_stranded_result(session_id, root_session_id, state_root)
            and not any(shared_layout.notices_directory(root_session_id, state_root).glob(f"{session_id}.*.json"))
            and not owner_lost.count_stranded_notices(session_id, root_session_id, state_root)
        ):
            wait_targets.release_wait_target(root_session_id, owner_status_file, session_id, state_root)
            registered_ids.remove(session_id)
            interrupted = wait_summary.interrupted_target(session_id, resolution, state_root)
            if interrupted is not None and interrupted_sessions is not None:
                interrupted_sessions.append(interrupted)
    origins: dict[str, set[str]] = {}
    for origin, identifiers in (
        ("status", listed_ids),
        ("result", result_ids),
        ("registered", registered_ids),
        ("transferred", transferred.keys()),
    ):
        for session_id in identifiers:
            if origin == "transferred" or _may_collect(session_id, recipient_session_id, state_root):
                origins.setdefault(session_id, set()).add(origin)
    return origins, None


def _may_collect(session_id: str, recipient: str | None, state_root: pathlib.Path | None) -> bool:
    transfer = delegation_ownership.lookup(session_id, state_root)
    return transfer is None or transfer.owner == recipient


def wait_for_result(
    *,
    environment: Mapping[str, str] | None = None,
    state_root: pathlib.Path | None = None,
    root_session_id: str | None = None,
) -> int:
    try:
        return _wait_for_result(environment=environment, state_root=state_root, root_session_id=root_session_id)
    except _WaitStateReadError as error:
        return _fail(
            str(error),
            6,
            next_action=("表示した記録のパスとエラーを添えてagents_serverの開発担当へ調査を依頼する。既存runを削除しない"),
        )


def _wait_for_result(
    *,
    environment: Mapping[str, str] | None = None,
    state_root: pathlib.Path | None = None,
    root_session_id: str | None = None,
) -> int:
    """自身が保持するsessionから、1回の巡回で回収できた終了時の結果と通知を全件返す。

    回収できたものは1件1行のJSON Linesで標準出力へ書く。1件ずつ返す形では、未回収の終了時の結果が
    残っている間は委譲元がその結果を消化する回数だけ起動を繰り返さないと、稼働中のsessionへ到達できない。
    回収の途中で終了時の結果の読取に失敗した場合は、同じ巡回で回収済みの本文を先に配送してから終わる。
    回収は結果ファイルと通知ファイルの削除を伴うため、その失敗を理由に配送を取りやめると回収済みの本文が失われる。
    読取の失敗は次の起動でも同じ状態で現れるため、その回の診断を1回遅らせても失われない。

    対象は、自身の書込主体の状態ファイルへ載るsessionと、終了時の結果ファイルが残るsessionの
    双方とする。後者を含めるのは、保持期限で一覧から外れたsessionの結果本文も回収するためである。
    対象集合は最初の待機の発行時点で登録簿へ保存し、再発行時も同じ集合を引き継ぐ。
    待機中に開始または再稼働したsessionも、巡回ごとに取得して対象へ追加する。
    状態ファイルはsession状態の投影であり、そこに対象が無いことからsessionの喪失を判定できない。
    終了時の結果と通知が無い場合は、投影が消失しても待機上限まで未終了として扱う。
    待機対象の登録も、`starting`を含む保持中sessionも0件の場合は、待機しても回収対象が生じないため、
    両方の不在を理由として標準エラーへ書き、即座に非0で終わる。
    待機中に全対象が登録簿で終了を示したまま結果も状態も残さなくなった場合も、回収途中の退避物が無ければ同じ理由で終わる。
    """
    logging_config.configure_logging()
    env = os.environ if environment is None else environment
    root_resolution = None if root_session_id is not None else shared_roots.resolve_conversation_root(env, state_root)
    try:
        identity = shared_roots.resolve_wait_identity(env, root_session_id, state_root)
    except ValueError as error:
        return _fail(
            f"agents_serverの待機ルートまたは状態書込主体を解決できません: {error}",
            4,
            next_action=error.next_action if isinstance(error, ActionableError) else _IDENTITY_NEXT_ACTION,
        )
    if identity is None:
        return _fail("agents_serverの状態ディレクトリを解決できません。", 4, next_action=_IDENTITY_NEXT_ACTION)
    root_session_id = identity.root_session_id
    own_status_path = shared_layout.status_directory(root_session_id, state_root) / identity.file_name
    recipient_session_id = (
        delegated_session.current_conversation_session_id(env)
        or env.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")
        or (root_session_id if not root_session_id.startswith(shared_roots.PROCESS_ROOT_PREFIX) else None)
    )
    result_directory = shared_layout.results_directory(root_session_id, state_root)
    run_directory = _wait_run_directory(root_session_id, identity.file_name, state_root)
    released_interruptions: list[dict[str, Any]] = []
    origins, target_error = _target_origins(
        own_status_path,
        result_directory,
        root_session_id,
        identity.file_name,
        state_root,
        released_interruptions,
        recipient_session_id=recipient_session_id,
    )
    if target_error is not None:
        message, code, next_action = target_error
        return _fail(message, code, next_action=next_action)
    current = _read_current(run_directory / "current.json")
    current_run_path = run_directory / f"{current.run_id}.json" if current is not None else None
    current_run_error: _WaitStateReadError | None = None
    try:
        current_run = _read_run(current_run_path) if current_run_path is not None else None
    except _WaitStateReadError as error:
        current_run = None
        current_run_error = error
    if isinstance(current_run, (wait_run.RunningRun, wait_run.PublishedRun)) and current_run_path is not None:
        stashed = {
            identifier
            for identifier in _stashed_wait_targets(current_run_path)
            if _may_collect(identifier, recipient_session_id, state_root)
        }
        if set(origins) | stashed == set(current_run.targets):
            for session_id in stashed:
                origins.setdefault(session_id, set()).add("run")
    ordered_ids = sorted(origins)
    own_sessions = _read_sessions(own_status_path)
    if not ordered_ids and (not own_status_path.exists() or own_sessions is not None):
        if (
            root_resolution is not None
            and root_resolution.root_session_id == root_session_id
            and not root_resolution.mapping_confirmed
        ):
            reason, next_action = shared_roots.unconfirmed_root_recovery(root_resolution, "atk agents wait")
            return _fail(reason, 4, next_action=next_action)
        awaiting = continuation_wait.continuation_notices(recipient_session_id, set(), state_root)
        if awaiting:
            continuation_wait.add_integration_queue_actions(awaiting, recipient_session_id, state_root)
            _print_public("\n".join(json.dumps(row, ensure_ascii=False) for row in awaiting), None)
            return 0
        return _absent_wait_result(identity.file_name, current_run_path, released_interruptions)
    if current_run_error is not None:
        raise current_run_error
    _LOG.info(
        "wait_start targets=%s origins=%s",
        ",".join(ordered_ids) or "none",
        ";".join(f"{session_id}:{','.join(sorted(origins[session_id]))}" for session_id in ordered_ids) or "none",
    )
    lock_directory = shared_layout.status_directory(root_session_id, state_root) / "wait-locks"
    if is_human_terminal():
        print(f"終了時の結果・通知を待機中: {', '.join(ordered_ids) or identity.file_name}", file=sys.stderr, flush=True)
    lock_directory.mkdir(parents=True, exist_ok=True)
    lock_path = lock_directory / f"{identity.file_name}.lock"
    with ExitStack() as resources, lock_path.open("a+b") as lock_file:
        owns_lock = False
        run_path: pathlib.Path | None = None
        # 排他の取得と結果の回収は同じ一回の待機期限を消費する。
        started = time.monotonic()
        deadline = started + get_cli_wait_timeout("main")
        try:
            try:
                acquire_lock(lock_file, blocking=False)
                owns_lock = True
            except OSError:
                _LOG.info("wait_lock_failed owner=%s targets=%s", identity.file_name, ",".join(ordered_ids) or "none")
                if is_human_terminal():
                    print(
                        f"先行する待機の終了を待機中: {', '.join(ordered_ids) or identity.file_name}",
                        file=sys.stderr,
                        flush=True,
                    )
                run_directory = _wait_run_directory(root_session_id, identity.file_name, state_root)
                current = _read_current(run_directory / "current.json")
                if current is None:
                    return _fail(
                        "同じ書込主体の旧形式の待機がlockを保持しています: "
                        f"owner={identity.file_name}, targets={','.join(ordered_ids) or 'none'}",
                        8,
                        next_action=_PRECEDING_WAIT_NEXT_ACTION,
                    )
                run_id = current.run_id
                run_path = run_directory / f"{run_id}.json"
                while not owns_lock:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _fail(
                            "先行する待機との競合が待機期限まで続いています: "
                            f"owner={identity.file_name}, run_id={run_id}, "
                            f"targets={','.join(ordered_ids) or 'none'}, run_path={run_path.resolve()}",
                            8,
                            next_action=_PRECEDING_WAIT_NEXT_ACTION,
                        )
                    time.sleep(min(1.0, remaining))
                    try:
                        acquire_lock(lock_file, blocking=False)
                        owns_lock = True
                    except OSError:
                        pass
            current_run_path = run_path if run_path is not None else _matching_current_wait_run(run_directory, ordered_ids)
            if current_run_path is not None:
                recorded = _read_run(current_run_path)
                if isinstance(recorded, wait_run.RunningRun):
                    if run_path is not None:
                        recorded = recorded.add_targets([*ordered_ids, *_stashed_wait_targets(current_run_path)])
                        ordered_ids = recorded.targets
                        _write_json(current_run_path, recorded.model_dump(exclude_unset=True))
                    run_path = current_run_path
                else:
                    return _consume_wait_result(
                        current_run_path, recipient_session_id=recipient_session_id, state_root=state_root
                    )
            else:
                run_id = uuid.uuid4().hex
                run_path = run_directory / f"{run_id}.json"
                created = wait_run.RunningRun(
                    run_id=run_id,
                    status="running",
                    targets=ordered_ids,
                    started_at=datetime.datetime.now(datetime.UTC).isoformat(),
                )
                _write_json(run_path, created.model_dump(exclude_unset=True))
                _write_json(run_directory / "current.json", wait_run.CurrentRun(run_id=run_id).model_dump())
            wait_targets.retain_wait_targets(root_session_id, identity.file_name, ordered_ids, state_root)

            # 上限はMCPの`wait`と同じ保持期間とホストの判定から導出する。CLIはMCPのツール呼び出しを経由しないため、
            # 委譲先セッションでもMCPクライアントの上限に由来する短縮を適用しない（`get_cli_wait_timeout`）。
            # 委譲元がメイン会話かサブエージェントかを判定できないため、MCPと同じくmainのbucketを用いる。
            body_writer = _BodyFileWriter()
            # 巡回の統括自身の待機だけが、起動コマンドが判定した次にやることと追加指示でも戻る。  # pyfltr: allow-comment
            signal_session = process_loop_schedule.orchestrator_session_id(env)
            if signal_session != recipient_session_id:
                signal_session = None
            wakeup = None
            watched_ids = set(ordered_ids)
            watched_files = delegation_ownership.change_paths(state_root)
            registry_directory = session_registry.registry_directory(state_root)
            if deadline > started:
                notices = shared_layout.notices_directory(root_session_id, state_root)
                owned_targets = shared_layout.wait_targets_directory(root_session_id, identity.file_name, state_root)

                def accepts_change(path: pathlib.Path) -> bool:
                    if path.parent == owned_targets:
                        return True
                    if path.parent == notices:
                        return path.name.partition(".")[0] in watched_ids
                    session_id = shared_layout.result_session_id(path)
                    if session_id is None:
                        return False
                    if session_id in watched_ids:
                        return True
                    result, _ = _read_result(path)
                    return result is not None and result.get("owner_status_file", "root.json") == identity.file_name

                watched_files.update(registry_directory / f"{session_id}.json" for session_id in ordered_ids)
                if signal_session is not None:
                    watched_files.update((process_loop_schedule.state_path(), process_loop_log.instruction_path()))
                wakeup = resources.enter_context(
                    agents_wait_changes.observe(
                        {result_directory, notices, owned_targets},
                        watched_files,
                        accepts=accepts_change,
                    )
                )
            while True:
                if wakeup is not None:
                    wakeup.clear()
                current_origins, target_error = _target_origins(
                    own_status_path,
                    result_directory,
                    root_session_id,
                    identity.file_name,
                    state_root,
                    released_interruptions,
                    recipient_session_id=recipient_session_id,
                )
                if target_error is not None:
                    message, code, next_action = target_error
                    return _publish_wait_result(run_path, with_next_action(message, next_action), code, stream="stderr")
                # 待機中の対象不在は、全対象の登録簿が終了を示す場合だけ確定する。
                # 状態投影の消失と登録簿の不在は待機開始後にsessionを喪失した根拠にならないため、その場合は待機上限まで待つ。
                if (
                    ordered_ids
                    and not current_origins
                    and not _stashed_wait_targets(run_path)
                    and all(
                        session_registry.resolve(session_id, state_root=state_root).state
                        is session_registry.Resolution.TERMINAL
                        for session_id in ordered_ids
                    )
                ):
                    _LOG.info("wait_return reason=absent owner=%s", identity.file_name)
                    absent_message = _absent_targets_message(identity.file_name)
                    interrupted_sessions = [
                        *released_interruptions,
                        *(
                            item
                            for session_id in ordered_ids
                            if session_id not in {entry["session_id"] for entry in released_interruptions}
                            and (
                                item := wait_summary.interrupted_target(
                                    session_id, session_registry.resolve(session_id, state_root=state_root), state_root
                                )
                            )
                            is not None
                        ),
                    ]
                    awaiting = continuation_wait.continuation_notices(recipient_session_id, set(), state_root)
                    continuation_wait.add_integration_queue_actions(awaiting, recipient_session_id, state_root)
                    if interrupted_sessions:
                        absent_message += "; " + wait_summary.interrupted_targets_text(interrupted_sessions)
                        if awaiting:
                            _print_public("\n".join(json.dumps(row, ensure_ascii=False) for row in awaiting), None)
                    elif awaiting:
                        output = "\n".join(json.dumps(row, ensure_ascii=False) for row in awaiting)
                        return _publish_wait_result(run_path, output, 0)
                    return _publish_wait_result(
                        run_path,
                        with_next_action(absent_message, _ABSENT_TARGETS_NEXT_ACTION),
                        10,
                        stream="stderr",
                    )
                for session_id in sorted(set(current_origins) - set(ordered_ids)):
                    if wakeup is not None:
                        watched_files.add(registry_directory / f"{session_id}.json")
                        watched_ids.add(session_id)
                    ordered_ids.append(session_id)
                    ordered_ids.sort()
                    if is_human_terminal():
                        print(f"終了時の結果・通知の待機対象を追加: {session_id}", file=sys.stderr, flush=True)
                    wait_targets.retain_wait_targets(root_session_id, identity.file_name, [session_id], state_root)
                    recorded = _read_run(run_path)
                    if not isinstance(recorded, wait_run.RunningRun):
                        raise _WaitStateReadError(f"対象を追加する待機runがrunningではありません: {run_path}")
                    _write_json(run_path, recorded.add_targets(ordered_ids).model_dump(exclude_unset=True))
                    _LOG.info(
                        "wait_target_added session_id=%s origins=%s",
                        session_id,
                        ",".join(sorted(current_origins[session_id])),
                    )
                status_paths = shared_layout.list_status_files(root_session_id, state_root)
                retry_status = _WaitRetryStatus(status_paths)
                owners = status_reader.load_root(root_session_id, state_root, reconcile_registry=False).sessions
                stranded_roots: list[str] | None = None
                collected: list[dict[str, Any]] = []
                result_turns: dict[str, int] = {}
                read_failure: str | None = None
                stash = run_path.with_suffix("")
                staged_transfers = {path.stem for path in (stash / "handoff-results").glob("*.json")}
                for session_id in ordered_ids:
                    if not _may_collect(session_id, recipient_session_id, state_root):
                        continue
                    grant = (
                        delegation_ownership.lookup(session_id, state_root)
                        if "transferred" in current_origins.get(session_id, ()) or session_id in staged_transfers
                        else None
                    )
                    history_path = None
                    receipt = None
                    if grant is not None:
                        result, read_error, notices, history_path, receipt = handoff_wait.take_transfer(
                            grant,
                            state_root=state_root,
                            active_route=(root_session_id, identity.file_name),
                            stash=stash,
                            write_history=body_writer.write,
                        )
                        if read_error is not None:
                            return _fail(
                                f"移譲したsession {session_id}の終了結果を回収できません: {read_error}",
                                6,
                                next_action=_READ_FAILURE_NEXT_ACTION,
                            )
                    else:
                        owner = owners.get(session_id, {}).get("owner_status_file")
                        if owner is not None and owner != identity.file_name:
                            continue
                        result, read_error = retained_results.take_result(
                            root_session_id,
                            session_id,
                            identity.file_name,
                            collector="atk-agents-wait",
                            state_root=state_root,
                            stash_path=run_path.with_suffix("") / "results" / f"{session_id}.json",
                        )

                        registry_resolved = "status" not in current_origins.get(session_id, set())
                        if registry_resolved and stranded_roots is None:
                            stranded_roots = status_reader.ownerless_root_session_ids(root_session_id, state_root)
                        if result is None and read_error is None and registry_resolved:
                            result, read_error = owner_lost.take_stranded_result(
                                session_id,
                                root_session_id,
                                collector="atk-agents-wait",
                                state_root=state_root,
                                stash_path=run_path.with_suffix("") / "results" / f"{session_id}.json",
                                roots=stranded_roots,
                            )
                        if read_error is not None:
                            read_failure = f"終了時の結果ファイルを読めません（{session_id}）: {read_error}\n本文は未配送です。"
                            break
                        notices = notice_inbox.take_notices(
                            root_session_id,
                            session_id,
                            state_root,
                            recipient_session_id=recipient_session_id,
                            owner_status_file=identity.file_name,
                            stash_directory=run_path.with_suffix("") / "notices",
                        )
                        if stranded_roots is None:
                            stranded_roots = status_reader.ownerless_root_session_ids(root_session_id, state_root)
                        notices.extend(
                            owner_lost.take_stranded_notices(
                                session_id,
                                root_session_id,
                                state_root,
                                recipient_session_id=recipient_session_id,
                                stash_directory=run_path.with_suffix("") / "notices",
                                roots=stranded_roots,
                            )
                        )
                    if result is not None:
                        seq = retained_results.stashed_result_turn(run_path.with_suffix("") / "results" / f"{session_id}.json")
                        if seq is not None:
                            result_turns[session_id] = seq
                        result["session_id"] = session_id
                        if isinstance(result.get("agent_message"), str):
                            # 書込に失敗した場合は配送前に終え、run別の退避物と待機対象の登録を残して次の待機で再配送する。
                            try:
                                result["agent_message_path"] = str(body_writer.write(session_id, result))
                            except (_managed_temp.ManagedTempError, OSError) as error:
                                return _fail(
                                    f"結果本文のファイルを書けません: session_id={session_id}: {error}",
                                    11,
                                    next_action=_BODY_FILE_NEXT_ACTION,
                                    session_id=session_id,
                                )
                        if notices:
                            result["notices"] = notices
                        if history_path is not None:
                            result["handoff_history_path"] = history_path
                        result = result_projection.concise_review_receipt(
                            _with_result_next_action(result, state_root), recipient_session_id
                        )
                        if history_path is not None:
                            result = result_projection.append_result_next_action(result, _HISTORY_NEXT_ACTION)
                        seconds = continuation_wait.continuation_wait_seconds(session_id, state_root=state_root)
                        if seconds is not None:
                            result = result_projection.append_result_next_action(
                                result, continuation_wait.continuation_action(seconds)
                            )
                        collected.append(result)
                        wait_targets.release_wait_target(root_session_id, identity.file_name, session_id, state_root)
                        continue
                    if grant is not None and session_id in current_origins:
                        end = handoff_wait.completed_without_result(
                            grant, state_root, receipt, notices, history_path, _HISTORY_NEXT_ACTION, run_directory
                        )
                        if end is not None:
                            if end.received:
                                wait_targets.release_wait_target(root_session_id, identity.file_name, session_id, state_root)
                            else:
                                wait_targets.retain_wait_targets(root_session_id, identity.file_name, [session_id], state_root)
                            _add_session_label(end.row, status_paths, session_id)
                            collected.append(end.row)
                            continue
                    if notices or history_path is not None:
                        response = _running_response(session_id, _session_output_activity(status_paths, session_id))
                        _add_session_label(response, status_paths, session_id)
                        if notices:
                            response["notices"] = notices
                            response["next_action"] = _notice_next_action(response.get("label"))
                        if history_path is not None:
                            response["handoff_history_path"] = history_path
                            response = result_projection.append_result_next_action(response, _HISTORY_NEXT_ACTION)
                        collected.append(response)
                    elif (
                        retry_seconds := _unnotified_api_retry(retry_status.find(session_id), run_directory, session_id)
                    ) is not None:
                        response = _running_response(session_id, _session_output_activity(status_paths, session_id))
                        _add_session_label(response, status_paths, session_id)
                        response["next_action"] = _api_retry_next_action(retry_seconds)
                        collected.append(response)
                if collected:
                    continuable = all(item.get("status") == "running" for item in collected)
                    wait_run.add_first_review_reply_actions(collected, result_turns, run_path.parent, state_root)
                    collected.extend(continuation_wait.continuation_notices(recipient_session_id, set(ordered_ids), state_root))
                    continuation_wait.add_integration_queue_actions(collected, recipient_session_id, state_root)
                    output = "\n".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in collected)
                    _LOG.info(
                        "wait_return reason=collected count=%d session_ids=%s",
                        len(collected),
                        ",".join(str(item["session_id"]) for item in collected),
                    )
                    return _publish_wait_result(
                        run_path,
                        output,
                        0,
                        continuable=continuable,
                        result_turns=result_turns,
                        recipient_session_id=recipient_session_id,
                        retain_for_handoff=recipient_session_id is not None and is_agent_environment(),
                    )
                if read_failure is not None:
                    return _publish_wait_result(
                        run_path, with_next_action(read_failure, _READ_FAILURE_NEXT_ACTION), 6, stream="stderr"
                    )

                signal = ""
                if signal_session is not None and process_loop_schedule.has_signal(signal_session):
                    signal = process_loop_schedule.take_signal(signal_session) or ""
                now = time.monotonic()
                remaining = deadline - now
                if signal_session is not None and not signal and remaining <= 0:
                    signal = process_loop_schedule.claim_service_load_notice(signal_session, environ=env)
                if signal:
                    _LOG.info("wait_return reason=process_loop_signal")
                    row = {
                        "status": "process_loop_signal",
                        "next_action": _PROCESS_LOOP_SIGNAL_NEXT_ACTION,
                        "agent_message": signal,
                    }
                    return _publish_wait_result(
                        run_path, json.dumps(row, ensure_ascii=False, separators=(",", ":")), 0, continuable=True
                    )
                if remaining <= 0:
                    selected = next(
                        (
                            session_id
                            for session_id in ordered_ids
                            if _session_is_retained(status_paths, session_id) is not False
                        ),
                        ordered_ids[0] if ordered_ids else None,
                    )
                    response = _running_response(
                        selected,
                        {} if selected is None else _session_output_activity(status_paths, selected),
                    )
                    if selected is not None:
                        _add_session_label(response, status_paths, selected)
                    response["next_action"] = _RERUN_WAIT_NEXT_ACTION
                    awaiting = continuation_wait.continuation_notices(recipient_session_id, set(ordered_ids), state_root)
                    output = "\n".join(
                        json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in (response, *awaiting)
                    )
                    _LOG.info("wait_return reason=timeout session_id=%s", selected or "none")
                    return _publish_wait_result(run_path, output, 3, continuable=True)
                poll_delay = _poll_seconds(now - started)
                if wakeup is None:
                    time.sleep(min(poll_delay, remaining))
                # 状態投影だけの変化、所有プロセスの終了、旧世代での変更は期限付きの再照合で回収する。  # pyfltr: allow-comment
                elif wakeup.wait(min(_POLL_MAX_SECONDS, remaining)):
                    throttle = min(now + poll_delay, deadline) - time.monotonic()
                    if throttle > 0:
                        time.sleep(throttle)
        finally:
            if owns_lock and not lock_file.closed:
                release_lock(lock_file)


def _retained_result_session_ids(result_directory: pathlib.Path, *, owner_status_file: str) -> set[str]:
    try:
        paths = tuple(result_directory.iterdir())
    except OSError:
        return set()
    retained: set[str] = set()
    for path in paths:
        identifier = shared_layout.result_session_id(path)
        if identifier is None or not path.is_file():
            continue
        result, error = _read_result(path)
        if error is not None:
            if owner_status_file == "root.json":
                retained.add(identifier)
            continue
        if result is None:
            continue
        recorded_owner = result.get("owner_status_file")
        if recorded_owner == owner_status_file or recorded_owner is None and owner_status_file == "root.json":
            retained.add(identifier)
    return retained


def _read_result(path: pathlib.Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(value, dict):
        return None, "最上位が辞書ではありません"
    return value, None


def _session_is_retained(paths: list[pathlib.Path], session_id: str) -> bool | None:
    parsed = False
    for path in paths:
        sessions = _read_sessions(path)
        if sessions is None:
            continue
        parsed = True
        if any(session["session_id"] == session_id for session in sessions):
            return True
    return False if parsed else None


def _session_output_activity(paths: list[pathlib.Path], session_id: str) -> dict[str, Any]:
    for path in paths:
        sessions = _read_sessions(path)
        if sessions is None:
            continue
        for session in sessions:
            if session["session_id"] != session_id:
                continue
            updated_at = session.get("updated_at")
            output_updated_at = session.get("output_updated_at")
            started_at = session.get("started_at")
            return result_projection.activity_projection(
                updated_at=updated_at if isinstance(updated_at, str) else None,
                output_updated_at=output_updated_at if isinstance(output_updated_at, str) else None,
                started_at=started_at if isinstance(started_at, str) else None,
                api_error=session.get("api_error") if isinstance(session.get("api_error"), dict) else None,
            )
    return {}


class _WaitRetryStatus:
    def __init__(self, paths: list[pathlib.Path]) -> None:
        self._paths = iter(paths)
        self._sessions: dict[str, dict[str, Any]] = {}

    def find(self, session_id: str) -> dict[str, Any] | None:
        while session_id not in self._sessions and (path := next(self._paths, None)) is not None:
            for session in _read_sessions(path) or ():
                self._sessions.setdefault(session["session_id"], session)
        return self._sessions.get(session_id)


def _unnotified_api_retry(session: dict[str, Any] | None, run_directory: pathlib.Path, session_id: str) -> int | None:
    if session is None:
        return None
    api_error = session.get("api_error")
    if session.get("engine") != "codex" or not isinstance(api_error, dict):
        return None
    first_at = api_error.get("first_at")
    if api_error.get("type") == resume_waits.USAGE_LIMIT_ERROR_TYPE or not isinstance(first_at, str):
        return None
    seconds = result_projection.elapsed_seconds(first_at)
    if seconds is None or seconds < state.API_RETRY_NOTICE_SECONDS:
        return None
    marker = run_directory / "api-retry-notices" / f"{session_id}.json"
    try:
        if json.loads(marker.read_text(encoding="utf-8")).get("first_at") == first_at:
            return None
    except FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError, AttributeError:
        pass
    _write_json(marker, {"first_at": first_at})
    return seconds


def _add_session_label(response: dict[str, Any], paths: list[pathlib.Path], session_id: str) -> None:
    """状態ファイルのsession一覧が持つ起動時の`label`を、未終了の待機応答へ加える。"""
    for path in paths:
        for session in _read_sessions(path) or ():
            if session["session_id"] == session_id:
                label = session.get("label")
                if isinstance(label, str) and label:
                    response["label"] = label
                return


def _read_sessions(path: pathlib.Path) -> list[dict[str, Any]] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError:
        return None
    sessions = value.get("sessions") if isinstance(value, dict) and value.get("version") == 1 else None
    if not isinstance(sessions, list):
        return None
    if any(not isinstance(session, dict) or not isinstance(session.get("session_id"), str) for session in sessions):
        return None
    return sessions


def _running_response(session_id: str | None, output_activity: Mapping[str, Any]) -> dict[str, Any]:
    """未終了の待機応答へ最後の活動からの経過を加える。

    対象を1件も解決できない場合は`session_id`を省き、`status`だけを返す。
    """
    response: dict[str, Any] = {"status": "running"}
    if session_id is not None:
        response = {"session_id": session_id, "status": "running"}
    response.update(output_activity)
    return _public_wait_response(response)
