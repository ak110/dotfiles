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

from agent_toolkit._atk import config_settings, lane_integration_input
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
    observations: list[process_loop_observe.RepositoryObservation] = []
    problems = []
    for repository in repositories:
        try:
            observations.append(_observe_repository(repository))
        except _ERRORS as error:
            problems.append(f"{repository.repo_id}: 公開状況を観測できない: {error}")
    context = process_loop_observe.Context(
        segment_started_at=now,
        supports_rotation=False,
        repositories=tuple(observations),
        version_mismatches=version_mismatches,
    )
    by_target = {observation.target: observation for observation in observations}
    items = tuple(_item(item, by_target.get(item.target)) for item in process_loop_observe.evaluate(now, context))
    return items, tuple(problems)


def _observe_repository(repository: config_settings.ConfiguredRepository) -> process_loop_observe.RepositoryObservation:
    """統合先checkout（`atk lane integrate`の既定の統合先と同じ作業ツリー）を渡して公開元を観測する。  pyfltr: allow-comment"""
    branch = process_loop_observe.public_branch(repository)
    if branch is None:
        return process_loop_observe.observe_repository(repository)
    try:
        worktree = lane_integration_input.default_target_worktree(repository.worktree, branch)
    except (OSError, ValueError) as error:
        return process_loop_observe.RepositoryObservation(repository.key, publication_problem=str(error))
    checkout = process_loop_observe.IntegrationCheckout(worktree, branch)
    return process_loop_observe.observe_repository(repository, checkout)


def _item(item: process_loop_observe.Item, observation: process_loop_observe.RepositoryObservation | None) -> m.Item:
    candidate = observation.publication if observation else None
    goal = None
    if item.kind == "publish" and candidate is not None:
        goal = m.PublishGoal(
            checkout=str(candidate.checkout.worktree),
            branch=candidate.checkout.branch,
            oid=candidate.head,
            remote=candidate.upstream.removeprefix("refs/remotes/").partition("/")[0],
            ref=f"refs/heads/{candidate.upstream.removeprefix('refs/remotes/').partition('/')[2]}",
        )
    # 期限前でもurgentのWIが未公開に残れば、公開するかを判断へ渡す（分岐していれば渡さない）。  # pyfltr: allow-comment
    early = bool(
        item.kind == "publish"
        and item.action is None
        and goal is not None
        and observation is not None
        and observation.unpublished_urgent
        and candidate is not None
        and not candidate.diverged
    )
    action = typing.cast(typing.Any, item.action)
    # paths条件付きのworkflowの判定に使う、公開先の公開前の先端（publishは追跡先、便は既定ブランチ）。  # pyfltr: allow-comment
    base = candidate.upstream_head if goal is not None and candidate is not None else None
    if item.action in ("release", "urgent_release") and observation is not None:
        base = observation.default_head
    return m.Item(
        id=item.id, kind=item.kind, target=item.target, text=item.text, action=action, goal=goal, early=early, base=base
    )


def capacity() -> m.CapacityObserved:
    """容量の窓の外部の観測。観測できない値は0や余裕ありと見なさずNoneで返す。  pyfltr: allow-comment"""
    return m.CapacityObserved(cpu_pressure=cpu_pressure(), usage_headroom=usage_headroom())


def cpu_pressure() -> float | None:
    """1分の負荷平均をコア数で割った値。負荷平均の無いWindowsでは1秒間のCPU使用率で代える。  pyfltr: allow-comment"""
    with contextlib.suppress(OSError, AttributeError):
        return round(os.getloadavg()[0] / (os.cpu_count() or 1), 3)
    try:
        import psutil  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        return round(psutil.cpu_percent(interval=1.0) / 100, 3)
    except ImportError, OSError, RuntimeError:
        return None


def usage_headroom() -> float | None:
    """利用枠の残りの比率の最小。利用枠を1つも観測していなければNone。  pyfltr: allow-comment"""
    try:
        used = [
            float(window["used_percent"])
            for window in usage_observation.snapshot()["current_windows"]
            if window.get("used_percent") is not None
        ]
    except OSError, ValueError, KeyError, TypeError:
        return None
    if not used:
        return None
    return round(max(0.0, min(1.0, *((100 - value) / 100 for value in used))), 3)


def service_versions() -> tuple[str, ...]:
    return process_loop_observe.observe_service_versions()
