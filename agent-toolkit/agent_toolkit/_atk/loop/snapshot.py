from __future__ import annotations

import datetime
import json
import pathlib
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from agent_toolkit._atk import status_resources
from agent_toolkit._atk.loop import (
    drain,
    merge_wait,
    periodic,
    publication_scope,
    release_items,
    runner,
    selection,
    state_file,
    supervisor_records,
)
from agent_toolkit._atk.loop.snapshot_format import _timeline_lines as _timeline_lines
from agent_toolkit._atk.loop.snapshot_format import format_text as format_text
from agent_toolkit._atk.loop.snapshot_format import summary_lines as summary_lines
from agent_toolkit._atk.loop.snapshot_lanes import LaneRow as LaneRow
from agent_toolkit._atk.loop.snapshot_lanes import _active_wis as _active_wis
from agent_toolkit._atk.loop.snapshot_lanes import _age_seconds as _age_seconds
from agent_toolkit._atk.loop.snapshot_lanes import _collect_lanes as _collect_lanes
from agent_toolkit._atk.loop.snapshot_lanes import _lane_row as _lane_row
from agent_toolkit._atk.serve import entry_index, process_loop_status
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import lease, listing_candidates
from agent_toolkit._atk.wi import readiness as wi_readiness
from agent_toolkit._atk.wi import uwi_scan as wi_uwi_scan
from agent_toolkit._common import private_notes as wi_private_notes


class OverdueJob(TypedDict):
    job: str
    overdue_seconds: int
    delivered_unperformed: bool


class HeldWake(TypedDict):
    delivery_id: object
    session: object
    items: list[object]
    reason: str


class SupervisorSummary(TypedDict):
    running: bool
    host: str
    orchestrator: object
    generation: object
    supervisor_id: object
    last_wake_at: float | None
    last_wake_age_seconds: int | None
    pending_count: int
    held_wakes: list[HeldWake]
    oldest_pending_age_seconds: int | None
    overdue_periodic: list[OverdueJob] | None
    periodic_in_flight: list[str] | None
    drain: dict[str, Any] | None
    """終了待ちの間だけ、残りの担当の数と待っている理由（`drain.view`）。  pyfltr: allow-comment"""


class Window(TypedDict):
    adopted_total: int | None
    adopted_non_merge: int | None
    added: int | None
    rotations: int | None


class Unassigned(TypedDict):
    count: int
    oldest: str | None


class RepositoryRow(TypedDict):
    """対象ごとの区分（`RepositorySnapshot.divisions`）とレーン数（`lane_presence.usage`）。  pyfltr: allow-comment"""

    target: str
    name: str
    divisions: dict[str, int]
    lanes: dict[str, Any] | None
    summary: str
    line: str


class QueueSummary(TypedDict):
    repositories: list[RepositoryRow] | None
    backlog_regular: int | None
    unassigned: dict[str, Unassigned] | None
    merge_wait_entries: dict[str, str] | None
    merge_elsewhere: Unassigned
    """公開担当の取り込み待ちの区分のマージ用AWI。公開担当の場所が取り込むため、未割当と滞留に数えない。

    pyfltr: allow-comment
    """
    merge: dict[str, int]
    hold: int
    cooldown: int
    unanswered_uwi: int
    high: dict[str, str]
    """着手できる`priority: high`のAWIと、その区分。  pyfltr: allow-comment"""


class VerificationQueue(TypedDict):
    capacity: int
    waiting: int
    oldest_wait_seconds: int


class CpuLoad(TypedDict):
    load1: float
    cpus: int


class Resources(TypedDict):
    verification_queue: VerificationQueue | None
    cpu_load: CpuLoad | None


class Snapshot(TypedDict):
    at: float
    target_non_merge_3h: int
    backlog_non_merge_3h: int | None
    verdict_non_merge_3h: process_loop_status.Verdict | None
    supervisor: SupervisorSummary
    windows: dict[str, Window]
    queue: QueueSummary | None
    next_release: dict[str, list[release_items.ReleaseItem]] | None
    lanes: list[LaneRow] | None
    recent_integrated_lanes: list[LaneRow] | None
    resources: Resources


def history(notes: pathlib.Path, now: float, *, revision: str = "HEAD") -> process_loop_status.History | None:
    """新規・採用の時刻を、process-loop画面の状況欄と同じ`process_loop_status._history`で読む。

    採用件数の定義を画面・`atk wi process-loop status`と一致させるため、履歴の読み方を写さない。
    private-notesがGitの作業ツリーでなければ、親のリポジトリを読まないよう未確認とする。  pyfltr: allow-comment
    """
    if not (notes / ".git").exists():
        return None
    return process_loop_status._history(notes, now, revision=revision)  # noqa: SLF001


def _adoptions(
    now: float, history: process_loop_status.History | None
) -> dict[str, process_loop_status.ThroughputWindow] | None:
    """画面と同じ採用数を求める。配分用に読んだキューを着手可能件数のためだけに再走査しない。  pyfltr: allow-comment"""
    if history is None:
        return None
    counts = process_loop_status._throughput(history, now)  # noqa: SLF001
    short, long = counts["windows"]
    return {"30m": short, "3h": long}


def _rotation_times(state: Mapping[str, Any] | None) -> list[float] | None:
    if state is None:
        return None
    rows = state.get("orchestrators")
    if not isinstance(rows, list):
        return []
    result: list[float] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        if row.get("predecessor"):
            stamp = row.get("started_at")
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                result.append(float(stamp))
    return result


def _count_window(times: Sequence[float] | None, now: float, window: int) -> int | None:
    return None if times is None else sum(now - window < stamp <= now for stamp in times)


def scan_entries(notes: pathlib.Path, *, cache_path: pathlib.Path | None = None) -> list[entry_index.IndexedEntry] | None:
    if not notes.is_dir():
        return None
    try:
        index = entry_index.EntryIndex(notes, cache_path=cache_path, verify_content=True)
        entries, warnings = index.scan(wi_constants.WI_STATES)
    except OSError, ValueError:
        return None
    return None if warnings else entries


def scan_queue(
    notes: pathlib.Path,
    now: float,
    entries: list[entry_index.IndexedEntry] | None,
    *,
    include_backlog: bool = True,
    actionable: set[str] | None = None,
    lane_rows: list[dict[str, Any]] | None = None,
) -> QueueSummary | None:
    """未割当・取り込み待ちの件数は、登録した対象ごとの区分（`RepositorySnapshot.divisions`）から数える。

    `lane_rows`（`lane_presence.resources`の結果）を渡すと、対象ごとのレーン数も求める。  pyfltr: allow-comment
    """
    # lane_presenceはこのモジュールを読み込むため、使う時に読み込んで循環を避ける。  pyfltr: allow-comment
    from agent_toolkit._atk.loop import lane_presence  # noqa: PLC0415

    if entries is None:
        return None
    now_utc = datetime.datetime.fromtimestamp(now, tz=datetime.UTC)
    try:
        resolver_cache: dict[str, str | None] = {}
        snapshot = wi_readiness.snapshot_from_index(entries, resolver_cache=resolver_cache)
        readiness = wi_readiness.calculate_readiness(
            notes,
            None,
            now=now_utc,
            snapshot=snapshot,
            branch_settings=wi_branches.registry(),
            resolver_cache=resolver_cache,
        )
    except OSError, ValueError:
        return None
    ready_set = listing_candidates.selection_names(snapshot, readiness)
    if actionable is not None:
        actionable.update(ready_set.intersection(readiness.ready))
    merge_counts: Counter[str] = Counter()
    here = selection.observer(runner.root())
    try:
        scopes = listing_candidates.configured_repo_snapshot(
            notes, entries=snapshot, branch_settings=wi_branches.registry(), partial_results=True, now=now_utc
        )
    except OSError, ValueError:
        return None
    repositories: list[RepositoryRow] = []
    division_of: dict[str, str] = {}
    for scope in scopes:
        if scope.problem is not None:
            continue
        divisions = here.divisions(scope)
        division_of.update(divisions.of)
        usage = None if lane_rows is None else lane_presence.usage(scope, lane_rows)
        summary = selection.repository_summary(divisions, "未取得" if usage is None else usage.text())
        repositories.append(
            {
                "target": scope.repository.key,
                "name": selection.target_name(scope),
                "divisions": divisions.counts(),
                "lanes": None if usage is None else usage.as_json(),
                "summary": summary,
                "line": f"{selection.target_name(scope)}: {summary}",
            }
        )
    candidates: dict[str, list[str]] = {"通常": [], "マージ用": [], "回答済みUWI": []}
    merge_wait_entries: dict[str, str] = {}
    elsewhere: list[str] = []
    hold_count = 0
    unanswered_uwi = 0
    high: dict[str, str] = {}
    for row in entries:
        if row.state not in wi_constants.WI_ACTIVE_STATES:
            continue
        is_ready = row.path.name in ready_set
        division = division_of.get(row.path.name)
        if division == listing_candidates.PUBLISHER_WAIT:
            elsewhere.append(row.path.name)
        elif (
            division is not None
            and row.path.name in readiness.ready
            and wi_constants.priority_of(row.metadata, row.kind) == "high"
        ):
            high[row.path.name] = division
        if row.kind == wi_constants.WI_TYPE_AWI:
            if row.state == "hold":
                hold_count += 1
            if division == listing_candidates.UNASSIGNED:
                branch = wi_filters.merge_branch(row.kind, row.metadata)
                if branch is None:
                    candidates["通常"].append(row.path.name)
                else:
                    candidates["マージ用"].append(row.path.name)
                    merge_wait_entries[row.path.name] = branch
            if row.metadata.get("merge_branch"):
                if row.state == "inbox" and is_ready:
                    merge_counts["ready"] += 1
                elif row.state in {"hold", "processing"}:
                    merge_counts[row.state] += 1
        elif row.kind == wi_constants.WI_TYPE_UWI and division == listing_candidates.UNASSIGNED:
            candidates["回答済みUWI"].append(row.path.name)
        elif (
            row.kind == wi_constants.WI_TYPE_UWI
            and not wi_uwi_scan.is_report(row.text)
            and not wi_uwi_scan.is_uwi_answered(row.text)
        ):
            unanswered_uwi += 1
    rows = [
        {
            "filename": row.path.name,
            "kind": row.kind,
            "state": row.state,
            "ready": row.path.name in ready_set,
            "merge_branch": bool(row.metadata.get("merge_branch")),
            "depends_on": row.metadata.get("depends_on"),
            "cooldown_until": row.metadata.get("cooldown_until"),
            "elsewhere": row.state == "processing" and lease.held_elsewhere(row.metadata, process_loop=True),
        }
        for row in entries
        if row.state in wi_constants.WI_ACTIVE_STATES
    ]
    return {
        "repositories": repositories,
        "backlog_regular": (
            process_loop_status.backlog_of(notes, rows, here.assigned if here.lanes_readable else None, now)
            if include_backlog
            else None
        ),
        "unassigned": None
        if not here.lanes_readable
        else {kind: {"count": len(names), "oldest": min(names, default=None)} for kind, names in candidates.items()},
        "merge_wait_entries": None if not here.lanes_readable else merge_wait_entries,
        "merge_elsewhere": {"count": len(elsewhere), "oldest": min(elsewhere, default=None)},
        "merge": {key: merge_counts[key] for key in ("ready", "hold", "processing")},
        "hold": hold_count,
        "cooldown": len(readiness.cooldown_pending),
        "unanswered_uwi": unanswered_uwi,
        "high": high,
    }


def _pending_item_timestamp(item: Mapping[str, Any]) -> float | None:
    queued = item.get("queued_at")
    if isinstance(queued, (int, float)) and not isinstance(queued, bool) and float(queued) > 0:
        return float(queued)
    raw_at = item.get("at")
    if isinstance(raw_at, (int, float)) and not isinstance(raw_at, bool) and float(raw_at) > 0:
        return float(raw_at)
    item_id = item.get("id")
    if isinstance(item_id, str) and item_id.startswith("msg-"):
        stamp_part = item_id.removeprefix("msg-").partition("-")[0]
        if stamp_part.isdigit():
            return int(stamp_part) / 1_000_000_000
    body = item.get("body")
    if isinstance(body, str) and body:
        try:
            return pathlib.Path(body).stat().st_mtime
        except OSError:
            return None
    return None


def _float_map(raw: object) -> dict[str, float]:
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(key): float(value) for key, value in raw.items() if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


def _periodic_flights(state: Mapping[str, Any]) -> list[dict[str, float | None]]:
    attempts = state.get("wake_attempts")
    return [
        {str(key): value for key, value in attempt["periodic"].items()}
        for attempt in (attempts.values() if isinstance(attempts, Mapping) else ())
        if isinstance(attempt, Mapping) and isinstance(attempt.get("periodic"), Mapping)
    ]


def _overdue_periodic(
    done: Mapping[str, float], state: Mapping[str, Any], now: float, *, draining: bool = False
) -> list[OverdueJob]:
    """単独で起こす期限を過ぎた定期の仕事と、その期限からの経過秒。

    スーパーバイザーの配送と同じ`periodic.due_jobs`で判定し、未達の伝言が0件でも定期の起こしの遅れを監査が区別できるようにする。
    pyfltr: allow-comment
    """
    origin = state.get("periodic_origin")
    sent = _float_map(state.get("periodic_sent"))
    due = periodic.due_jobs(
        done,
        sent,
        float(origin) if isinstance(origin, (int, float)) and not isinstance(origin, bool) else None,
        _periodic_flights(state),
        now,
        pressed=lambda: process_loop_status.claude_quota_pressed(now),
        publishing=publication_scope.publishing_place,
        draining=draining,
    )
    # 動かしているコマンドと、渡す項目になったコマンドの結果は、起動の遅れではない。  # pyfltr: allow-comment
    runs, pending = state.get("periodic_runs"), state.get("pending")
    advancing = {*(runs if isinstance(runs, Mapping) else ())} | {
        item.get("periodic") for item in (pending if isinstance(pending, list) else ()) if isinstance(item, Mapping)
    }
    return [
        {
            "job": item.job.key,
            "overdue_seconds": max(0, int(now - item.standalone_at)),
            # 配送済みで実施の記録がない仕事は、届いていない仕事と区別する（期限は再通知の期限）。  pyfltr: allow-comment
            "delivered_unperformed": item.job.key in sent and (item.last is None or sent[item.job.key] > item.last),
        }
        for item in due
        if item.standalone_at is not None and item.job.key not in advancing
    ]


def _periodic_in_flight(done: Mapping[str, float], state: Mapping[str, Any]) -> list[str]:
    """今回の期日の分を配送の成否の照会中の伝言が運ぶ定期の仕事。`overdue_periodic`から除かれる仕事と一致する。

    前回の実施より前の回を運ぶ照会は今回の期日を覆わないため含めない（`periodic.due_jobs`と同じ扱い）。
    pyfltr: allow-comment
    """
    return sorted({key for flight in _periodic_flights(state) for key, value in flight.items() if value == done.get(key)})


def _supervisor_summary(directory: pathlib.Path, state: Mapping[str, Any] | None, now: float) -> SupervisorSummary:
    pending = (state or {}).get("pending")
    attempts = (state or {}).get("wake_attempts")
    held: list[HeldWake] = [
        {"delivery_id": ident, "session": entry.get("session"), "items": entry["items"], "reason": "受理・未配送の確証待ち"}
        for ident, entry in (attempts.items() if isinstance(attempts, Mapping) else ())
        if isinstance(entry, Mapping) and isinstance(entry.get("items"), list)
    ]
    excluded = {key for row in held for key in row["items"] if isinstance(key, str)}
    waiting = [
        item
        for item in (pending if isinstance(pending, list) else ())
        if isinstance(item, Mapping) and supervisor_records.deliverable(item) and item.get("id") not in excluded
    ]
    pending_times = [stamp for item in waiting if (stamp := _pending_item_timestamp(item)) is not None]
    oldest_pending = max(0, int(now - min(pending_times))) if pending_times else None
    done = periodic.read_observed(directory)
    waiting_end = drain.view(directory, state)
    raw_wake = (state or {}).get("last_wake_at")
    last_wake = (
        float(raw_wake) if isinstance(raw_wake, (int, float)) and not isinstance(raw_wake, bool) and raw_wake > 0 else None
    )
    return {
        "running": state_file.is_running(directory),
        "host": lease.host_name(),
        "orchestrator": (state or {}).get("orchestrator"),
        "generation": (state or {}).get("generation"),
        "supervisor_id": (state or {}).get("supervisor_id"),
        "last_wake_at": last_wake,
        "last_wake_age_seconds": _age_seconds(last_wake, now),
        "pending_count": len(waiting),
        "held_wakes": held,
        "oldest_pending_age_seconds": oldest_pending,
        # 状態か実施の記録を読めないときは期限超過を判定できずNoneにし、空の配列（超過なし）と区別する。  pyfltr: allow-comment
        "overdue_periodic": None
        if state is None or done is None
        else _overdue_periodic(done, state, now, draining=waiting_end is not None),
        "periodic_in_flight": None if state is None or done is None else _periodic_in_flight(done, state),
        "drain": waiting_end,
    }


def collect(
    directory: pathlib.Path | None = None,
    private_notes: pathlib.Path | None = None,
    *,
    now: float | None = None,
    cache_path: pathlib.Path | None = None,
) -> Snapshot:
    resolved_now = time.time() if now is None else float(now)
    resolved_dir = runner.root() if directory is None else directory
    resolved_notes = wi_private_notes.default_private_notes() if private_notes is None else private_notes
    state = state_file.read(resolved_dir)
    supervisor = _supervisor_summary(resolved_dir, state, resolved_now)
    entries = scan_entries(resolved_notes, cache_path=cache_path)
    # lane_presenceはこのモジュールを読み込むため、使う時に読み込んで循環を避ける。  pyfltr: allow-comment
    from agent_toolkit._atk.loop import lane_presence  # noqa: PLC0415

    queue = scan_queue(resolved_notes, resolved_now, entries, lane_rows=lane_presence.resources()[0])
    changes = history(resolved_notes, resolved_now)
    rotations = _rotation_times(state)
    added_times = None if changes is None else [float(stamp) for stamp in changes[0].values()]
    adoptions = _adoptions(resolved_now, changes)

    windows: dict[str, Window] = {
        label: {
            "adopted_total": None if adoptions is None else adoptions[label]["adopted"],
            "adopted_non_merge": None if adoptions is None else adoptions[label]["adopted_regular"],
            "added": _count_window(added_times, resolved_now, duration),
            "rotations": _count_window(rotations, resolved_now, duration),
        }
        for label, duration in (("30m", process_loop_status.INTERVAL), ("3h", process_loop_status.WINDOW))
    }

    lanes, recent_integrated = _collect_lanes(supervisor["supervisor_id"], resolved_now, resolved_dir)
    pressure = status_resources.queue_pressure(resolved_now)
    load = status_resources.load_pressure()
    return {
        "at": resolved_now,
        "target_non_merge_3h": process_loop_status.TARGET_REGULAR_3H,
        "backlog_non_merge_3h": None if queue is None else queue["backlog_regular"],
        # 終了待ちの場所は新しい仕事を始めないため、処理量の不足を不具合と判定しない。  # pyfltr: allow-comment
        "verdict_non_merge_3h": None
        if supervisor["drain"] is not None
        else process_loop_status.verdict(
            windows["3h"]["adopted_non_merge"], None if queue is None else queue["backlog_regular"]
        ),
        "supervisor": supervisor,
        "windows": windows,
        "queue": queue,
        "next_release": None if entries is None else release_items.collect(entries),
        "lanes": lanes,
        "recent_integrated_lanes": recent_integrated,
        "resources": {
            "verification_queue": (
                None
                if pressure is None
                else {"capacity": pressure[0], "waiting": pressure[1], "oldest_wait_seconds": int(pressure[2])}
            ),
            "cpu_load": None if load is None else {"load1": load[0], "cpus": load[1]},
        },
    }


SNAPSHOT_GUIDE = "atk wi process-loop snapshotで確かめる"


def _efficiency_wi_line(directory: pathlib.Path, entries: list[entry_index.IndexedEntry]) -> str | None:
    linked = periodic.efficiency_wi(directory)
    if linked is None:
        return None
    matched = next((row for row in entries if row.path.name == linked), None)
    if matched is None or matched.state != "inbox":
        return None
    return f"  - 効率の点検でつないだWI: {linked}（inbox）。枠が空いたら通常のWIより先に着手する。"


def queue_lines(
    directory: pathlib.Path,
    queue: Mapping[str, Any],
    entries: list[entry_index.IndexedEntry],
    merge_line: str | None = None,
) -> list[str]:
    """再配分を判断する時に使う、未割当の件数と効率の点検でつないだWIの行。  pyfltr: allow-comment"""
    pending = [
        f"{kind}{row['count']}件（最古{row['oldest']}）"
        for kind, row in queue["unassigned"].items()
        if row["count"] and (merge_line is None or kind != "マージ用")
    ]
    lines = (
        [f"  - 未割当WI（ready・inbox）: {'、'.join(pending)}。全候補の配分と前回から残った理由を確かめる。"] if pending else []
    )
    if elsewhere := queue.get("merge_elsewhere", {}).get("count"):
        lines.append(f"  - 公開担当の取り込み待ち: マージ用{elsewhere}件。公開担当の場所が取り込むため、ここでは割り当てない。")
    if merge_line is not None:
        action = (
            "。全候補の配分と前回から残った理由を確かめる。"
            if not pending and queue["unassigned"].get("マージ用", {}).get("count")
            else ""
        )
        lines.append(f"  - {merge_line}{action}")
    efficiency = _efficiency_wi_line(directory, entries)
    return lines if efficiency is None else [*lines, efficiency]


def merge_wait_line(queue: QueueSummary | None, state: Mapping[str, Any] | None, now: float, *, observed: bool = False) -> str:
    entries = None if queue is None else queue.get("merge_wait_entries")
    previous = None if state is None else state.get("merge_wait")
    if observed and entries is not None:
        previous = merge_wait.advance(previous, {"at": now, "entries": entries})
    return merge_wait.line(merge_wait.summarize(entries, previous, now))


def regular_adoptions(notes: pathlib.Path, now: float, *, revision: str = "HEAD") -> int | None:
    adoptions = _adoptions(now, history(notes, now, revision=revision))
    return None if adoptions is None else adoptions["3h"]["adopted_regular"]


def shortfall_lines(
    directory: pathlib.Path,
    private_notes: pathlib.Path,
    *,
    now: float,
    queue: QueueSummary | None = None,
    counts: dict[str, int | None] | None = None,
) -> list[str]:
    """3時間の非マージ採用が目標に届かないときに、キューの再判定の伝言へ添える実績・目標と対象レーンの工程別所要。

    件数は`_adoptions`、判定は積み残しを見る`process_loop_status.verdict`、レーンは`_collect_lanes`、
    工程の行は`_timeline_lines`を使い、同じ入力の`snapshot`と同じ値を示す。
    `queue`は呼び出し元が同じ時刻に読んだ`scan_queue`の結果で、省くとここで読む。
    対象は直近に統合したレーン、なければ最長稼働中のレーンとする。
    終了待ちの間は、新しい仕事を始めないため不足を示さず空を返す。
    目標を満たすときはレーンを集計せず空を返し、読めない値は対象なしと区別して未取得と示す。  pyfltr: allow-comment
    """
    if drain.read(directory) is not None:
        return []
    target = process_loop_status.TARGET_REGULAR_3H
    actual = regular_adoptions(private_notes, now)
    if counts is not None:
        counts["処理量"] = actual
    if actual is None:
        return [f"  - 処理量: 3時間の非マージ採用を取得できず、目標{target}件と比べられない。{SNAPSHOT_GUIDE}。"]
    if queue is None:
        queue = scan_queue(private_notes, now, scan_entries(private_notes))
    waiting = None if queue is None else queue["backlog_regular"]
    result = process_loop_status.verdict(actual, waiting)
    if counts is not None:
        counts["未達"] = None if result is None else int(result == "未達")
    if result is None:
        return [
            f"  - 処理量: 3時間の非マージ採用 {actual}件 / 目標{target}件。積み残しを取得できず、"
            f"供給分を処理済みかを判定できない。{SNAPSHOT_GUIDE}。"
        ]
    if result != "未達":
        return []
    head = f"  - 処理量: 3時間の非マージ採用 {actual}件 / {process_loop_status.target_text(actual, waiting)}。"
    supervisor_id = (state_file.read(directory) or {}).get("supervisor_id")
    if not isinstance(supervisor_id, str) or not supervisor_id:
        return [f"{head}スーパーバイザーの状態を読めず、対象レーンと工程別の所要は未取得。{SNAPSHOT_GUIDE}。"]
    lanes, recent = _collect_lanes(supervisor_id, now, directory)
    if lanes is None or recent is None:
        return [f"{head}レーンの登録を読めず、工程別の所要は未取得。{SNAPSHOT_GUIDE}。"]
    if recent:
        lane, kind = recent[0], "直近に統合したレーン"
    elif lanes:
        lane, kind = lanes[0], "直近3時間の統合が無いため最長稼働中のレーン"
    else:
        return [f"{head}直近3時間に統合したレーンも稼働中のレーンも無い。"]
    return [f"{head}{kind}: {lane['lane']}", *(f"  {line}" for line in _timeline_lines(lane["timeline"]))]


def dumps_json(data: Snapshot) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)
