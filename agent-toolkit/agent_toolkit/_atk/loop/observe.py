"""常駐スケジューラーの観測。外部（WIキュー、Git、稼働中のサービス）を読むのはこのモジュールだけである。  pyfltr: allow-comment

公開・リリース・バージョンの不一致の判定は旧統括と同じ`process_loop_observe`の関数を使う（撤去の段S7でここへ移す）。
WIの所有はprocessingのリース（w3）の所有会話で、`read_queue`の1か所で読む。スケジューラーは観測ごとに`renew_leases`で
自分が着手したWIのリースを延ばし、止まれば延長が途絶えてリースの期限でWIが選定の対象へ戻る。
"""

from __future__ import annotations

import contextlib
import datetime
import os
import typing

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import children
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.wi import background_sync, lease, listing, process_loop_observe, uwi_scan
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_STATE_PROCESSING, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.formatters import body_summary, parse_source
from agent_toolkit._atk.wi.priority import priority_of
from agent_toolkit._common import usage_observation
from agent_toolkit._common.next_action import ActionableError

_ERRORS = (OSError, ValueError, ActionableError)


def observe(now: float, version_mismatches: tuple[str, ...], *, scheduler_id: str = "") -> m.Observed:
    if scheduler_id:
        renew_leases(scheduler_id, now)
    queue = read_queue()
    notices, problems = _repository_items(now, version_mismatches)
    return m.Observed(queue=queue.model_copy(update={"problems": (*queue.problems, *problems)}), notices=notices)


def read_queue() -> m.QueueSnapshot:
    notes = uwi_scan.private_notes_root()
    if notes is None:
        return m.QueueSnapshot(problems=("private-notesを解決できない",))
    background_sync.schedule(notes)
    try:
        snapshots = listing.configured_repo_snapshot(notes, partial_results=True)
    except _ERRORS as error:
        return m.QueueSnapshot(problems=(f"WIキューを読めない: {error}",))
    rows: list[m.QueueRow] = []
    problems = [f"{snapshot.repository.repo_id}: {snapshot.problem}" for snapshot in snapshots if snapshot.problem]
    for snapshot in snapshots:
        branch = snapshot.repository.branch
        for path, repo, text, state, kind in snapshot.entries:
            if state not in (WI_STATE_INBOX, WI_STATE_PROCESSING) or kind is None:
                continue
            metadata = (parse_frontmatter(text) or ({}, ""))[0]
            answered = kind != WI_TYPE_UWI or uwi_scan.is_uwi_answered(text)
            merge_branch = metadata.get("merge_branch") if kind == WI_TYPE_AWI else None
            rows.append(
                m.QueueRow(
                    file=path.name,
                    repo=repo,
                    branch=branch,
                    type=kind,
                    state=state,
                    ready=state == WI_STATE_INBOX and answered and path.name in snapshot.readiness.ready,
                    priority=priority_of(metadata),
                    source=parse_source(text),
                    merge_branch=str(merge_branch) if merge_branch and parse_source(text) == "implement" else None,
                    summary=body_summary(text, 300)[:300],
                    owner=_owner(metadata) if state == WI_STATE_PROCESSING else None,
                )
            )
    unique = {(row.repo, row.file): row for row in rows}
    return m.QueueSnapshot(rows=tuple(sorted(unique.values(), key=lambda row: row.file)), problems=tuple(problems))


def _owner(metadata: dict) -> str | None:
    held = lease.Lease.parse(metadata.get(lease.KEY))
    return held.session if held else None


def renew_leases(scheduler_id: str, now: float) -> None:
    notes = uwi_scan.private_notes_root()
    if notes is None:
        return
    observer = lease.observer({children.SESSION_ENV: scheduler_id})
    lease.reconcile(notes, now=datetime.datetime.fromtimestamp(now, datetime.UTC), observer=observer)


def _repository_items(now: float, version_mismatches: tuple[str, ...]) -> tuple[tuple[m.Item, ...], tuple[str, ...]]:
    try:
        repositories = config_settings.resolve_configured_repositories()
    except _ERRORS as error:
        return (), (f"登録リポジトリを解決できない: {error}",)
    observations = []
    problems = []
    for repository in repositories:
        try:
            observations.append(process_loop_observe.observe_repository(repository))
        except _ERRORS as error:
            problems.append(f"{repository.repo_id}: 公開状況を観測できない: {error}")
    context = process_loop_observe.Context(
        segment_started_at=now,
        supports_rotation=False,
        repositories=tuple(observations),
        version_mismatches=version_mismatches,
    )
    items = tuple(
        m.Item(id=item.id, kind=item.kind, target=item.target, text=item.text, action=typing.cast(typing.Any, item.action))
        for item in process_loop_observe.evaluate(now, context)
    )
    return items, tuple(problems)


def capacity() -> m.CapacityObserved:
    """容量の窓の外部の観測（1分の負荷平均をコア数で割った値と、利用枠の残りの比率の最小）。  pyfltr: allow-comment"""
    try:
        cpu = os.getloadavg()[0] / (os.cpu_count() or 1)
    except OSError, AttributeError:
        cpu = 0.0
    headroom = 1.0
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        used = [
            float(window["used_percent"])
            for window in usage_observation.snapshot()["current_windows"]
            if window.get("used_percent") is not None
        ]
        headroom = min([1.0, *((100 - value) / 100 for value in used)])
    return m.CapacityObserved(cpu_pressure=round(cpu, 3), usage_headroom=round(max(0.0, headroom), 3))


def service_versions() -> tuple[str, ...]:
    return process_loop_observe.observe_service_versions()
