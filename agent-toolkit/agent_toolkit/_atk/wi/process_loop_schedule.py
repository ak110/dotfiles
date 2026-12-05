"""巡回の起動コマンドが判定した「次にやること」の保存と配送、統括の待機。

統括（巡回の会話）が時機を自分で測らないよう、前景の起動コマンドが60秒ごとに観測して項目を求め、
状態ファイルへ保存する。観測と判定は`process_loop_observe`、点検担当などの起動は`process_loop_checks`が持つ。統括へは起動入力、PostToolUseの制御通知、待機コマンドの3経路で、
同じ項目を会話ごとに1回だけ届ける。

状態ファイルは状態ディレクトリの`process-loop-schedule.json`の1つで、配送済みの識別子は
直近の統括の会話3つ分だけ保つ。開始時のWI集合は同じディレクトリの1ファイルを区間ごとに置き換える。  pyfltr: allow-comment
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import math
import os
import pathlib
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable, Mapping
from typing import Any

from filelock import FileLock

from agent_toolkit._atk import config_repositories
from agent_toolkit._atk.wi import process_loop_log, process_loop_observe
from agent_toolkit._common import process_loop_session
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.delegated_session import current_conversation_session_id, is_delegated
from agent_toolkit._common.runtime_environment import environment
lazy from agent_toolkit._common.progress_service_load import claim_service_load_notice

EVALUATE_INTERVAL_SECONDS = 60
VERSION_INTERVAL_SECONDS = 600
"""公開バージョンと稼働バージョンの照合は子プロセスと接続を伴うため、判定の周期より長い間隔で行う。  pyfltr: allow-comment"""
PAYG_PROBE_INTERVAL_SECONDS = 300
"""上限の接近中も、従量課金の可用性を確かめるリクエストは短い間隔で繰り返さない。  pyfltr: allow-comment"""
RENDER_LIMIT = 3000
HEADING = "起動コマンドが判定した次にやること:"
WAIT_TIMEOUT_SECONDS = 1800
WAIT_TIMEOUT_EXIT = 3

_DELIVERED_SESSIONS = 3
_LAUNCH_KEY = "launch_delivered"
_POLL_SECONDS = 2.0


def state_path() -> pathlib.Path:
    return process_loop_session.control_root() / "process-loop-schedule.json"


def _baseline_path() -> pathlib.Path:
    return process_loop_session.control_root() / "process-loop-schedule-baseline.json"


def _read() -> dict[str, Any]:
    try:
        value = json.loads(state_path().read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return {}
    return value if isinstance(value, dict) and value.get("version") == 1 else {}


@contextlib.contextmanager
def _locked(timeout: float = 10) -> Generator[dict[str, Any]]:
    """状態を排他して読み、ブロックの終了時に書き戻す。  pyfltr: allow-comment"""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path.with_suffix(".lock"), timeout=timeout):
        state = _read() or {"version": 1}
        before = json.dumps(state, sort_keys=True)
        yield state
        if json.dumps(state, sort_keys=True) != before:
            atomic_write(path, json.dumps(state, ensure_ascii=False))


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _integration_checkout(value: object) -> process_loop_observe.IntegrationCheckout | None:
    data = _dict(value)
    worktree, branch, selection = (data.get(key) for key in ("worktree", "branch", "selection"))
    if not isinstance(worktree, str) or not isinstance(branch, str) or not isinstance(selection, str):
        return None
    path, selection_path = pathlib.Path(worktree), pathlib.Path(selection)
    if path.is_absolute() and branch and selection_path.is_absolute():
        return process_loop_observe.IntegrationCheckout(path, branch, selection_path)
    return None


def inspection_evidence() -> tuple[dict[str, pathlib.Path], list[process_loop_observe.Item]]:
    state = _read()
    selections = {
        key: checkout.selection
        for key, entry in _dict(state.get("integration_checkouts")).items()
        if (checkout := _integration_checkout(entry)) is not None and checkout.selection is not None
    }
    return selections, [item for item in _items(state) if item.kind in {"publish", "publication_check"}]


def record_integration_checkout(worktree: pathlib.Path, branch: str, selection: pathlib.Path) -> None:
    environ = environment()
    session = current_conversation_session_id(environ)
    if session is None or orchestrator_session_id(environ) != session:
        return
    location = config_repositories.git_storage(worktree)
    if location is None:
        return
    matches = [repo for repo in process_loop_observe.configured_repositories() if repo.common_dir == location.common_dir]
    if len(matches) > 1:
        # 追跡refを解決できない間も、branchの設定に識別情報が残る。  pyfltr: allow-comment
        remote = process_loop_observe.run_git(worktree, "config", "--get", f"branch.{branch}.remote")
        merge = process_loop_observe.run_git(worktree, "config", "--get", f"branch.{branch}.merge")
        matches = [
            repo
            for repo in matches
            if remote == "origin" and (public := process_loop_observe.public_branch(repo)) and merge == f"refs/heads/{public}"
        ]
    if len(matches) != 1:
        return
    with _locked() as state:
        if isinstance(_dict(state.get("segment")).get("started_at"), (int, float)):
            checkouts = _dict(state.get("integration_checkouts"))
            checkouts[matches[0].key] = {"worktree": str(worktree), "branch": branch, "selection": str(selection.resolve())}
            state["integration_checkouts"] = checkouts


def _items(state: Mapping[str, Any]) -> list[process_loop_observe.Item]:
    result = []
    switch = state.get("connection_switch")
    if isinstance(switch, dict):
        result.append(process_loop_observe.Item(str(switch["id"]), "rotate", "", str(switch["text"])))
    for raw in state.get("items", ()):
        if isinstance(raw, dict):
            try:
                result.append(process_loop_observe.Item(str(raw["id"]), str(raw["kind"]), str(raw["target"]), str(raw["text"])))
            except KeyError:
                continue
    return result


def segment_started_at() -> float | None:
    value = _dict(_read().get("segment")).get("started_at")
    return float(value) if isinstance(value, (int, float)) else None


def claim_payg_probe(segment: float, now: float) -> bool:
    with _locked() as state:
        if _dict(state.get("segment")).get("started_at") != segment or state.get("connection_switch"):
            return False
        last = state.get("last_payg_probe")
        if isinstance(last, (int, float)) and 0 <= now - last < PAYG_PROBE_INTERVAL_SECONDS:
            return False
        state["last_payg_probe"] = now
    return True


def record_connection_switch(segment: float, reason: str) -> bool:
    with _locked() as state:
        if _dict(state.get("segment")).get("started_at") != segment:
            return False
        if reason not in {"imminent", "reached", "payg_budget"}:
            state.pop("connection_switch", None)
            return False
        if state.get("connection_switch"):
            return False
        description = (
            "従量課金の週予算は無効または上限に到達した"
            if reason == "payg_budget"
            else "サブスク枠は次の作業の区切りまでに尽きる見込みか、既に上限に達した"
        )
        state["connection_switch"] = {
            "id": f"rotate:{segment}:claude-connection",
            "text": (
                f"Claude統括の接続を見直す: {description}。"
                "進行中の原子的な操作を終えたら、新たな作業は始めず「統括の交代」の手順を行う"
            ),
        }
    return True


def _delivered(state: Mapping[str, Any], session_id: str | None) -> set[str]:
    segment = _dict(state.get("segment"))
    delivered = set(segment.get(_LAUNCH_KEY, ()))
    sessions = _dict(state.get("delivered"))
    if session_id is not None:
        delivered.update(sessions.get(session_id, ()))
    return delivered


def pending(session_id: str) -> list[process_loop_observe.Item]:
    state = _read()
    delivered = _delivered(state, session_id)
    return [item for item in _items(state) if item.id not in delivered]


def mark_delivered(session_id: str, ids: Iterable[str]) -> None:
    identifiers = list(ids)
    if not identifiers:
        return
    with _locked() as state:
        _record_delivered(state, session_id, identifiers)


def _record_delivered(state: dict[str, Any], session_id: str, identifiers: list[str]) -> None:
    sessions = _dict(state.get("delivered"))
    known = [value for value in sessions.pop(session_id, ()) if isinstance(value, str)]
    sessions[session_id] = sorted({*known, *identifiers})
    while len(sessions) > _DELIVERED_SESSIONS:
        sessions.pop(next(iter(sessions)))
    state["delivered"] = sessions


def _fit(items: list[process_loop_observe.Item]) -> tuple[list[process_loop_observe.Item], int]:
    shown: list[process_loop_observe.Item] = []
    size = len(HEADING)
    for item in items:
        line = f"\n- {item.text}"
        reserve = len("\n- ほか999件は次の配送で示す")
        if size + len(line) + reserve > RENDER_LIMIT and shown:
            break
        shown.append(item)
        size += len(line)
    return shown, len(items) - len(shown)


def render(items: list[process_loop_observe.Item]) -> str:
    """見出しと項目ごとの行を3000文字以内で返す。収まらない項目は件数だけ示す。  pyfltr: allow-comment"""
    if not items:
        return ""
    shown, rest = _fit(items)
    lines = [HEADING, *(f"- {item.text}" for item in shown)]
    if rest:
        lines.append(f"- ほか{rest}件は次の配送で示す")
    return "\n".join(lines)[:RENDER_LIMIT]


def take_for_launch() -> str:
    """起動入力へ足す本文を返し、その区間の起動で配送済みにする。状態が無ければ空文字列を返す。  pyfltr: allow-comment"""
    try:
        with _locked() as state:
            delivered = _delivered(state, None)
            items = [item for item in _items(state) if item.id not in delivered]
            shown, _ = _fit(items)
            if not shown:
                return ""
            segment = state.setdefault("segment", {})
            segment[_LAUNCH_KEY] = sorted({*segment.get(_LAUNCH_KEY, ()), *(item.id for item in shown)})
            return render(items)
    except (OSError, ValueError) as error:
        process_loop_log.append("schedule_launch_failed", error=type(error).__name__, detail=str(error))
        return ""


def take_signal(session_id: str, *, instructions: bool = True, lock_timeout: float = 10) -> str | None:
    """未配送の項目と（指定時は）追加指示を本文にし、配送済み・消費済みにする。無ければNone。  pyfltr: allow-comment"""
    parts: list[str] = []
    with _locked(timeout=lock_timeout) as state:
        delivered = _delivered(state, session_id)
        items = [item for item in _items(state) if item.id not in delivered]
        shown, _ = _fit(items)
        if shown:
            _record_delivered(state, session_id, [item.id for item in shown])
            parts.append(render(items))
    if instructions and process_loop_log.has_instructions():
        with process_loop_log.launch_instructions(timeout=lock_timeout) as body:
            pass
        if body:
            parts.append("process-loopへの追加指示:\n" + body)
    return "\n\n".join(parts) if parts else None


def delivered_new_work(session_id: str) -> set[str]:
    """統括へ配送済みの新着の通知の識別子（`<種類>:<ファイル名>`）を返す。  pyfltr: allow-comment"""
    prefix = "new_work:"
    return {value.removeprefix(prefix) for value in _delivered(_read(), session_id) if value.startswith(prefix)}


def has_signal(session_id: str) -> bool:
    return bool(pending(session_id)) or bool(process_loop_log.read_instructions())


def orchestrator_session_id(environ: Mapping[str, str]) -> str | None:
    """呼び出した会話が識別済みの常駐の統括（委譲先・--onceでない）なら、その会話IDを返す。  pyfltr: allow-comment"""
    identifier = process_loop_session.identified_process_loop_session_id(environ)
    if identifier is None or is_delegated(environ) or environ.get(process_loop_session.ONCE_ENV) == "1":
        return None
    current = current_conversation_session_id(environ)
    return identifier if current in (None, identifier) else None


# --- 起動コマンドの観測 ---  # pyfltr: allow-comment


def _record_baseline() -> dict[str, Any]:
    from agent_toolkit._atk import config  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import entries, snapshot, uwi_scan  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.constants import WI_STATES, WI_TYPE_UWI  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    notes = uwi_scan.private_notes_root()
    if notes is None:
        return {}
    rows = tuple(entries.iter_entries(notes, WI_STATES, None))
    path = _baseline_path()
    digest = snapshot.save(path, rows)
    unanswered = sorted(
        snapshot.identifiers(row for row in rows if row[4] == WI_TYPE_UWI and uwi_scan.answer_label(row[2]) == "unanswered")
    )
    return {
        json.dumps([repo.repo_id, repo.branch]): {
            "repo": repo.repo_id,
            "branch": repo.branch,
            "path": str(path),
            "notes": str(notes.resolve()),
            "digest": digest,
            "unanswered": unanswered,
        }
        for repo in config.resolve_configured_repositories()
    }


def _reconcile_leases(now: float, orchestrator: str | None) -> tuple[str, ...]:
    """監視中の統括（交代元を含む）と稼働中の委譲先のリースを延長し、所有者の消えたリースを解放する。

    リース欄の無いprocessingの項目のファイル名を返す。  pyfltr: allow-comment
    """
    from agent_toolkit._atk.wi import lease, uwi_scan  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    notes = uwi_scan.private_notes_root()
    if notes is None:
        return ()
    result = lease.reconcile(
        notes, now=datetime.datetime.fromtimestamp(now, datetime.UTC), observer=lease.observer(orchestrator=orchestrator)
    )
    return tuple(item.name for item in result.unleased) if result is not None else ()


def _observe_new_work(state: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    from agent_toolkit._atk.wi import background_sync, queue_changes, uwi_scan, wait  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    segment = _dict(state.get("segment"))
    sources = segment.get("baseline")
    notes = uwi_scan.private_notes_root()
    if not isinstance(sources, dict) or not sources or notes is None:
        return ()
    background_sync.schedule(notes)
    stamp = wait.index_stamp(wait.index_path(notes))
    previous = _dict(state.get("new_work"))
    if stamp is not None and stamp == previous.get("stamp") and previous.get("segment") == segment.get("started_at"):
        return tuple((str(key), str(line)) for key, line in previous.get("items", ()))
    # 投入元の会話を持つ回答は投入元へ届くため、統括の項目にしない。  # pyfltr: allow-comment
    result, _answers = queue_changes.scan(notes, sources, set())
    found = tuple(sorted(result.items()))
    state["new_work"] = {"stamp": stamp, "segment": segment.get("started_at"), "items": [list(entry) for entry in found]}
    return found


def _observe_merges(state: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """巡回の対象のinboxにある、`source: implement`で`merge_branch`を持つAWIを返す。

    キューが変わらなければ前回の結果を使う。  pyfltr: allow-comment
    """
    from agent_toolkit._atk.wi import entries, uwi_scan, wait  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_TYPE_AWI  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.entry_text import parse_frontmatter  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.formatters import parse_source  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    notes = uwi_scan.private_notes_root()
    targets = sorted({repo.repo_id for repo in process_loop_observe.configured_repositories()})
    if notes is None or not targets:
        return ()
    stamp = wait.index_stamp(wait.index_path(notes))
    previous = _dict(state.get("merges"))
    if stamp is not None and stamp == previous.get("stamp") and previous.get("targets") == targets:
        return tuple((str(name), str(target)) for name, target in previous.get("items", ()))
    found = sorted(
        {
            (path.name, repo)
            for path, repo, body, _state, kind in entries.iter_entries(
                notes, (WI_STATE_INBOX,), targets, WI_TYPE_AWI, indexed=True
            )
            if kind == WI_TYPE_AWI
            and parse_source(body) == "implement"
            and (parse_frontmatter(body) or ({}, ""))[0].get("merge_branch")
        }
    )
    state["merges"] = {"stamp": stamp, "targets": targets, "items": [list(entry) for entry in found]}
    return tuple(found)


def begin_segment(now: float, *, supports_rotation: bool, engine: str, preserve_integrations: bool = False) -> None:
    """開始時のWI集合を固定し、外部照会は統括起動後の定期処理へ渡す。  pyfltr: allow-comment"""
    try:
        baseline = _record_baseline()
    except Exception as error:  # noqa: BLE001  # 開始時集合を記録できなくても巡回は止めない
        process_loop_log.append("schedule_baseline_failed", error=type(error).__name__, detail=str(error))
        baseline = {}
    with _locked() as state:
        if not preserve_integrations:
            state.pop("integration_checkouts", None)
        state["segment"] = {
            "started_at": now,
            "supports_rotation": supports_rotation,
            "engine": engine,
            "baseline": baseline,
            _LAUNCH_KEY: [],
        }
        state.pop("items", None)
        state.pop("versions", None)
        state.pop("connection_switch", None)


def refresh(
    now: float,
    *,
    observe_versions: Callable[[], tuple[str, ...]] | None = None,
    expected_segment: float | None = None,
    orchestrator: str | None = None,
) -> list[process_loop_observe.Item]:
    """観測して判定し、結果を状態ファイルへ保存する。観測ごとの失敗はログへ残して残りを続ける。  pyfltr: allow-comment"""
    state = _read()
    segment = _dict(state.get("segment"))
    if not isinstance(segment.get("started_at"), (int, float)):
        return []
    if expected_segment is not None and segment["started_at"] != expected_segment:
        return []
    repositories: list[process_loop_observe.RepositoryObservation] = []
    checkouts = _dict(state.get("integration_checkouts"))
    try:
        for repo in process_loop_observe.configured_repositories():
            try:
                checkout = _integration_checkout(checkouts.get(repo.key))
                repositories.append(
                    process_loop_observe.observe_repository(repo, checkout)
                    if checkout is not None
                    else process_loop_observe.observe_repository(repo)
                )
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                process_loop_log.append("schedule_repository_failed", target=repo.key, error=type(error).__name__)
                problem = f"{repo.worktree} の公開観測に失敗した（{type(error).__name__}）"
                repositories.append(process_loop_observe.RepositoryObservation(repo.key, publication_problem=problem))
    except (OSError, ValueError) as error:
        process_loop_log.append("schedule_repository_failed", error=type(error).__name__, detail=str(error))
    versions = _dict(state.get("versions"))
    checked_at = versions.get("checked_at")
    mismatches = tuple(str(value) for value in versions.get("mismatches", ()))
    host = versions.get("host")
    starting_host_version = segment.get("process_loop_observe.host_version")
    if not isinstance(checked_at, (int, float)) or now - checked_at >= VERSION_INTERVAL_SECONDS:
        mismatches = (process_loop_observe.observe_service_versions if observe_versions is None else observe_versions)()
        engine = str(segment.get("engine") or "")
        current = process_loop_observe.host_version(engine) if engine else None
        recorded = starting_host_version
        if recorded is None:
            starting_host_version = current
        host = (
            f"ホスト本体（{engine}）の導入済みのバージョンが統括の起動時と異なる（起動時: {recorded}、現在: {current}）。"
            "次の区切りで更新後の配布物を使う会話へ交代する"
            if current is not None and recorded is not None and current != recorded
            else None
        )
        versions = {"checked_at": now, "mismatches": list(mismatches), "host": host}
    unleased = _reconcile_leases(now, orchestrator)
    try:
        new_work = _observe_new_work(state)
    except Exception as error:  # noqa: BLE001  # キューを走査できない回は前回の結果を使わず項目を出さない
        process_loop_log.append("schedule_new_work_failed", error=type(error).__name__, detail=str(error))
        new_work = ()
    try:
        merges = _observe_merges(state)
    except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # 走査できない回は項目を出さず、巡回の監視を止めない
        process_loop_log.append("schedule_merges_failed", error=type(error).__name__, detail=str(error))
        merges = ()
    context = process_loop_observe.Context(
        float(segment["started_at"]),
        bool(segment.get("supports_rotation")),
        tuple(repositories),
        (*mismatches, *((host,) if isinstance(host, str) else ())),
        new_work,
        merges,
        unleased,
    )
    items = process_loop_observe.evaluate(now, context)
    with _locked() as current_state:
        if _dict(current_state.get("segment")).get("started_at") != segment["started_at"]:
            return items
        current_state["items"] = [dataclasses.asdict(item) for item in items]
        current_state["evaluated_at"] = now
        current_state["versions"] = versions
        if starting_host_version is not None:
            current_state["segment"]["process_loop_observe.host_version"] = starting_host_version
        if "new_work" in state:
            current_state["new_work"] = state["new_work"]
        if "merges" in state:
            current_state["merges"] = state["merges"]
    return items


# --- 点検担当と振り返りの起動 ---  # pyfltr: allow-comment


# --- 統括の待機 ---  # pyfltr: allow-comment


class _SignalSource:
    """統括の次にやることと追加指示を、委譲先の待機を終わらせる新着として渡す。  pyfltr: allow-comment"""

    def __init__(self, session_id: str, environ: Mapping[str, str]) -> None:
        self._session_id = session_id
        self._environ = environ

    def paths(self) -> set[pathlib.Path]:
        return {state_path(), process_loop_log.instruction_path()}

    def take(self) -> str | None:
        return take_signal(self._session_id) if has_signal(self._session_id) else None

    def at_deadline(self) -> str | None:
        return claim_service_load_notice(self._session_id, environ=self._environ) or None


def wait_for_signal(
    timeout: float,
    *,
    children_wait: Callable[[_SignalSource, float], int] | None = None,
    environ: Mapping[str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """統括の待機。配下の終了・通知、次にやること、追加指示のどれかが届くまで待つ。

    `children_wait`は配下の待機（`atk agents wait`）を、この信号でも終わる形で、同じ期限（`clock`の時刻）まで実行する。
    期限は開始時に1回だけ決め、配下が無い（終了コード10）時は残りの時間で信号だけを待つ。
    通知があれば0、時間切れは3。  pyfltr: allow-comment
    """
    from agent_toolkit._atk import outcome  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    environment = os.environ if environ is None else environ
    session_id = orchestrator_session_id(environment)
    if session_id is None:
        outcome.report_failure(
            "巡回の統括の会話から実行されていない",
            next_action="委譲先や--onceの会話では使わず、子の結果は`atk agents wait`で待つ",
        )
        return 1
    if not math.isfinite(timeout) or timeout < 0:
        timeout = WAIT_TIMEOUT_SECONDS
    deadline = clock() + min(timeout, WAIT_TIMEOUT_SECONDS)
    if children_wait is not None:
        code = children_wait(_SignalSource(session_id, environment), deadline)
        if code != _NO_CHILDREN_EXIT:
            return code
    while True:
        if has_signal(session_id) and (body := take_signal(session_id)):
            print(body, flush=True)
            return 0
        remaining = deadline - clock()
        if remaining <= 0:
            if notice := claim_service_load_notice(session_id, environ=environment):
                print(notice.strip(), flush=True)
                return 0
            print(
                "配下の終了・通知、次にやること、追加指示は現れなかった。`atk wi process-loop wait`を再実行して待機を続ける。",
                file=sys.stderr,
            )
            return WAIT_TIMEOUT_EXIT
        sleep(min(_POLL_SECONDS, remaining))


_NO_CHILDREN_EXIT = 10
"""`atk agents wait`が待機対象の不在を示す終了コード。  pyfltr: allow-comment"""


def changed(previous: object) -> str | None:
    """状態ファイルの目印（inode・大きさ・更新時刻）が前回と異なれば新しい値を、同じか読めなければNoneを返す。

    置き換えの書き込みは同じ時刻の刻みに収まることがあるため、更新時刻だけでは比べない。  pyfltr: allow-comment
    """
    try:
        stat = os.stat(state_path())
    except OSError:
        return None
    current = f"{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"
    return None if current == previous else current
