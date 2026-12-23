from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime
import ipaddress
import json
import os
import pathlib
import subprocess
from collections.abc import Mapping
from functools import cache, partial
from typing import Any

import yaml

from agent_toolkit._agents_server import (
    progress_evidence,
    progress_evidence_lifecycle,
    progress_findings,
    progress_history,
    runtime_version,
    shared_roots,
)
from agent_toolkit._atk import git_sync_lock, lane_records, status_resources
from agent_toolkit._atk.config_settings import ConfiguredRepository
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.git_sync_lock import RepoLockTimeoutError
from agent_toolkit._atk.loop import lane_presence, selection
from agent_toolkit._atk.serve import config as serve_config
from agent_toolkit._atk.serve import versions
from agent_toolkit._atk.wi import constants, filters, frontmatter, lease, listing, listing_candidates, snapshot, waits
from agent_toolkit._atk.wi.repo import resolve_repo_id
from agent_toolkit._common import (
    display_time,
    loop_cgroup,
    released_leftovers,
    session_activity,
    session_state,
    state_paths,
    wi_layout,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command as git


@dataclasses.dataclass
class Report:
    attention: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    repositories: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    lanes: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    sessions: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    freshness: dict[str, Any] = dataclasses.field(default_factory=dict)
    unconfirmed: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    priority_publications: list[dict[str, str]] = dataclasses.field(default_factory=list)

    def issue(self, kind: str, target: str | None = None, **facts: Any) -> None:
        self.attention.append({"kind": kind, **({"target": target} if target else {}), **facts})

    def unknown(self, source: str, reason: str, target: str | None = None, **facts: Any) -> None:
        self.unconfirmed.append({"source": source, "reason": reason, **({"target": target} if target else {}), **facts})


def _repository(
    report: Report,
    scope: listing.RepositorySnapshot,
    observed: progress_findings.ScopeEvidence,
    assigned: progress_evidence.Assignments,
    now: float,
    owners: listing.OwnerView,
) -> None:
    repo = scope.repository
    key = repo.key
    states = collections.Counter(entry[3] for entry in scope.entries if entry[4] == constants.WI_TYPE_AWI)
    sizes = _regular_lane_sizes(scope, observed.registered_wis)
    blocked = scope.readiness.blocked_reasons
    blockers = collections.Counter(blocked.values())
    report.repositories.append(
        {
            "target": key,
            "repo": repo.repo_id,
            "branch": repo.branch,
            "counts": {state: states[state] for state in ("inbox", "processing", "hold")},
            "divisions": None if observed.divisions is None else observed.divisions.counts(),
            "cooldown": blockers["cooldown-until"],
            "waiting_dependency": sum(count for reason, count in blockers.items() if reason.startswith("dependency-")),
            "lanes": None if observed.usage is None else observed.usage.as_json(),
            "lane_wis": list(sizes),
            "line": None
            if observed.divisions is None or observed.usage is None
            else selection.repository_line(scope, observed.divisions, observed.usage.text()),
        }
    )
    if report.freshness.get("wi_queue") == status_resources.WI_QUEUE_LOCAL_LOCK_DEFERRED:
        report.repositories[-1]["local_ready_inbox"] = (
            [] if observed.divisions is None else observed.divisions.names(listing_candidates.UNASSIGNED)
        )
        return
    if (
        sizes
        and observed.unassigned
        and observed.usage is not None
        and len(observed.usage.states) >= observed.usage.limit
        and sum(sizes) < _UNDERFILLED_MEAN * len(sizes)
    ):
        report.issue("lane_underfilled", key, lane_wis=list(sizes), waiting=len(observed.unassigned))
    if observed.unattended:
        report.issue("repository_unassigned", key, count=len(observed.unattended))
    if observed.available_wis:
        report.issue(
            "lane_capacity_idle",
            key,
            available=0 if observed.usage is None else observed.usage.limit - len(observed.usage.states),
            wis=observed.available_wis,
        )
    for wi, (reflected, waiting, available_since) in sorted(observed.reflections.items()):
        waiting = True if wi in blocked or wi in observed.scheduled_observations else waiting
        worker = assigned.for_wi(key, wi)
        result = progress_findings.observation_status(
            reflected=reflected,
            waiting=waiting,
            assigned=worker,
            available_since=available_since,
            now=now,
        )
        if result == "action":
            report.issue("observation_unassigned", key, wi=wi)
        elif result == "unknown":
            lacking = [
                text
                for value, text in (
                    (reflected, "反映したか（公開したcommitと稼働中の版で確かめる）"),
                    (waiting, "待つものがあるか（WIの`depends_on`と期限の記録で確かめる）"),
                    (worker, "観測の担当（`atk agents list`で確かめ、いなければ付ける）"),
                    (available_since, "観測を始められる時刻（WIの観測の記録で確かめる）"),
                )
                if value is None
            ]
            report.unknown("observation", f"根拠が不足: {'、'.join(lacking) or '観測を始められる時刻が正しくない'}", key, wi=wi)
    for wi, reason in observed.observation_deadlines:
        report.issue("observation_deadline", key, wi=wi, reason=reason)
    if observed.overruns is None:
        report.unknown("duration", "採用実績が不足し、見込み超過を判定できない", key)
    else:
        overdue, missing = observed.overruns
        for wi, elapsed, median, samples, fallback in overdue:
            lanes = [
                {"lane": lane.label, "session_id": session, "state": "active"}
                for (target, session), lane in assigned.lane_records.items()
                if target == key and wi in lane.pending and session in observed.live_lanes
            ]
            report.issue(
                "time_overrun",
                key,
                wi=wi,
                elapsed_seconds=int(elapsed),
                median_seconds=int(median),
                samples=samples,
                since="selection" if fallback else "processing",
                lanes=lanes,
            )
        if missing:
            report.unknown("duration", "経過の起点または比較できる実績がない", key, wis=missing)
    for wi in progress_evidence_lifecycle.awaiting_push(scope, assigned, frozenset(entry[0].name for entry in scope.entries)):
        report.issue("integrated_not_published", key, wi=wi)
    _waiting_long(
        report,
        scope,
        owners,
        waiting=observed.scheduled_observations | {wi for wi, reason in blocked.items() if reason == "cooldown-until"},
    )


LONG_PROCESSING_SECONDS = 24 * 3600
"""着手から長くたった処理中としてユーザーへ示す経過。

プロセスを記録できない会話の所有は自動で照合するため除く。  pyfltr: allow-comment
"""

REPEATED_RECHECK = 7
"""再確認の待ち直しが続く項目としてユーザーへ示す回数（間隔24時間で約1週間）。  pyfltr: allow-comment"""


def _waiting_long(
    report: Report,
    scope: listing.RepositorySnapshot,
    owners: listing.OwnerView,
    *,
    waiting: frozenset[str],
) -> None:
    """長く処理中の項目・判定できない処理中・待ち直しの続く再確認を要対応へ出す。  pyfltr: allow-comment"""
    key = scope.repository.key
    for path, _, text, state, _ in scope.entries:
        parsed = frontmatter.parse_frontmatter(text)
        metadata = parsed[0] if parsed is not None else {}
        if state == constants.WI_STATE_PROCESSING:
            if lease.processless_conversation(lease.holder_of(metadata)):
                continue
            owner = owners.describe(path.name, metadata)
            # 別の場所が持つ処理中は、その場所の`atk status`が示す。  # pyfltr: allow-comment
            if owner is None or owner["status"] == str(lease.Status.OTHER_HOST):
                continue
            facts = {
                "owner_kind": owner["kind"],
                "host": owner["host"],
                "place": owner["place"],
                "owner_status": owner["status"],
                "elapsed_seconds": owner["elapsed_seconds"],
            }
            if owner["status"] == str(lease.Status.UNKNOWN):
                report.issue("processing_unknown", key, wi=path.name, **facts)
            elif path.name not in waiting and int(str(owner["elapsed_seconds"])) >= LONG_PROCESSING_SECONDS:
                report.issue("processing_long", key, wi=path.name, **facts)
        elif constants.WI_COOLDOWN_RECHECK_KEY in metadata:
            count = waits.recheck_count(dict(metadata))
            if count >= REPEATED_RECHECK:
                report.issue("recheck_repeated", key, wi=path.name, rechecks=count)


_UNDERFILLED_MEAN = 5
"""通常のレーンの平均WI件数の下限。

これ未満は1レーン8〜12件の基本の約半分を下回り、WIあたりのレーンの固定費が基本の約2倍を超える。  pyfltr: allow-comment
"""


def _regular_lane_sizes(scope: listing.RepositorySnapshot, registered: tuple[frozenset[str], ...]) -> tuple[int, ...]:
    """回収前の登録のうち、統合レーン以外のWI件数を返す。  pyfltr: allow-comment"""
    merges = {path.name for path, _, text, _, kind in scope.entries if filters.merge_branch_of_text(kind, text) is not None}
    return tuple(len(names) for names in registered if not filters.is_integration_lane(names, merges))


def _sessions(
    report: Report,
    assigned: progress_evidence.Assignments,
    active_commands: dict[tuple[str, str], bool],
    now: float,
    *,
    filter_targets: frozenset[str] | None = None,
) -> None:
    related = {session for target, session in assigned.lane_records if filter_targets is None or target in filter_targets}
    if filter_targets is not None:
        for _ in range(len(assigned.session_rows)):
            additions = {
                session
                for session, row in assigned.session_rows.items()
                if isinstance(parent := row.get("parent_session_id"), str) and parent in related
            } - related
            if not additions:
                break
            related.update(additions)
    for (target, session), lane in sorted(assigned.lane_records.items()):
        if filter_targets is not None and target not in filter_targets:
            continue
        worktree = assigned.lane_worktrees.get((target, session))
        head = progress_history.checked(partial(_head, worktree), None) if worktree else None
        report.lanes.append(
            {
                "target": target,
                "lane": lane.label,
                "session_id": session,
                "pending_wis": sorted(lane.pending),
                "processed_wis": sorted(lane.processed),
                "integrated": lane.integrated,
                "worktree": str(worktree) if worktree else None,
                "head": head,
                "commit_progress": head != lane.initial_head if head and lane.initial_head else None,
                "command_active": active_commands.get((target, session)),
            }
        )
    session_fields = ("parent_session_id", "engine", "model", "started_at", "status", "result_available")
    for session, source in sorted(assigned.session_rows.items()):
        if filter_targets is not None and session not in related:
            continue
        row = {key: source[key] for key in session_fields if isinstance(source.get(key), str | bool)}
        saved = progress_history.checked(partial(progress_history.read_timestamp, source.get("updated_at"), now), None)
        row.update(session_id=session, seconds_since_activity=int(now - saved) if saved is not None else None)
        started = progress_history.checked(partial(progress_history.read_timestamp, source.get("started_at"), now), None)
        if started is not None:
            row["elapsed_seconds"] = int(now - started)
        report.sessions.append(row)
    if assigned.review_history_missing or assigned.plan_missing:
        report.unknown("review", "管理表または対応する計画を確認できない")
    for target, session, description in progress_evidence_lifecycle.review_problems(assigned):
        report.issue("review_unresolved", target, session_id=session, description=description)
    for (target, wi), description in sorted(assigned.pending_handoffs.items()):
        report.issue("handoff_pending", target, wi=wi, description=description)
    for target, session, activity, commit in progress_evidence_lifecycle.stalled_lanes(
        assigned, now, progress_findings.SELF_CHECK_INTERVAL_SECONDS, active_commands=active_commands
    ):
        report.issue(
            "lane_stalled",
            target,
            session_id=session,
            inactive_seconds=int(now - activity),
            commit_age_seconds=int(now - commit),
        )


def _head(worktree: pathlib.Path) -> str | None:
    result = git.run(
        ["rev-parse", "--verify", "HEAD"],
        cwd=worktree,
        text=True,
        capture_output=True,
        timeout=2,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        recover_stale_lock=False,
    )
    return versions.full_oid(result.stdout.strip()) if not result.returncode else None


def _resources(report: Report, now: float) -> None:
    if (load := status_resources.load_pressure()) is not None:
        report.freshness["cpu"] = {"load_1m": round(load[0], 2), "cores": load[1]}
        if load[0] >= 2 * load[1]:
            report.issue(
                "cpu_saturated",
                load_1m=round(load[0], 2),
                cores=load[1],
                description="長い試行・計測・分析スクリプトの開始を負荷が下がるまで見送る（担当の起動数は負荷だけでは減らさない）",
            )
    else:
        report.unknown("cpu", "OSの負荷を確認できない")
    pressure, occupied = status_resources.queue_pressure(now), status_resources.occupied_slots()
    if pressure is not None and occupied is not None:
        slots, waiting, age = pressure
        report.freshness["verification"] = {"slots": slots, "occupied": occupied, "waiting": waiting, "wait_seconds": int(age)}
        if waiting >= slots * 3 or age >= 15 * 60:
            report.issue("verification_saturated", slots=slots, occupied=occupied, waiting=waiting, wait_seconds=int(age))
    else:
        report.unknown("verification", "pyfltrの共有検証枠を確認できない")


def _released_leftovers(report: Report) -> None:
    try:
        leftovers = released_leftovers.released_leftovers()
    except OSError as error:
        report.unknown("released_leftovers", f"解放した委譲先の登録を読めない（{type(error).__name__}）")
        return
    for leftover in leftovers:
        report.issue(
            "released_delegate_leftover",
            session_id=leftover.session_id,
            pid=leftover.pid,
            cwd=leftover.cwd,
            service=leftover.server_instance,
            parent_pid=leftover.parent_pid,
            released_reason=leftover.released_reason,
            released_at=display_time.local_iso(leftover.released_at) if leftover.released_at else None,
            description=(
                f"pid={leftover.pid}（親pid={leftover.parent_pid}、作業ディレクトリ={leftover.cwd or '不明'}）は"
                f"解放済み（{leftover.released_reason}、"
                f"{display_time.format_display_iso(leftover.released_at or '', unknown='時刻不明')}）の登録に載ったCLIで、"
                "解放の後も生きている。所有世代の管理サービスの退役を妨げうるため、成果を確かめてから止めるか、"
                "止めずに残す理由を記録する"
            ),
        )


def _versions(report: Report, progress: listing.ProgressWiSnapshot, home: pathlib.Path) -> None:
    checkout = versions.dotfiles_checkout(home)
    if checkout is None:
        return
    for scope in progress.repositories:
        repository = scope.repository
        if repository.common_dir != checkout / ".git":
            continue
        # 比べる先は、自動更新が最後に当てた版（配布元の作業ツリーのHEAD）とする。  pyfltr: allow-comment
        # 手元の`origin/develop`の先端と比べると、CIの途中でまだ当てていない公開を要対応に出す。  pyfltr: allow-comment
        _tracking, branch = versions.latest_publication(checkout, local_only=True)
        published = _head(checkout)
        serve_revision = None
        try:
            config = serve_config.resolve_config(read_only=True)
            host = {"0.0.0.0": "127.0.0.1", "::": "::1", "localhost": "127.0.0.1"}.get(config.host, config.host)
            if ipaddress.ip_address(host).is_loopback:
                serve_revision = versions.serve_running(host, config.port)
        except ActionableError, OSError, ValueError:
            pass
        observed = versions.check_versions(
            checkout,
            published,
            published_branch=branch,
            serve_revision=serve_revision,
            include_serve=True,
            agents=runtime_version.observe(),
        )
        for check in observed:
            if check.status == "mismatch":
                report.issue(
                    "published_version_mismatch",
                    repository.key,
                    service=check.service,
                    running=check.running,
                    published=check.published,
                )
            elif check.status == "unavailable":
                report.unknown(
                    "published_version", "公開中または稼働中のバージョンを確認できない", repository.key, service=check.service
                )
        for row in report.repositories:
            if row["target"] == repository.key:
                row["versions"] = [
                    {
                        "service": check.service,
                        "running": check.running,
                        "published": check.published,
                        "running_label": check.running_label,
                        "published_label": check.published_label,
                        "status": check.status,
                    }
                    for check in observed
                ]


def _coordinator() -> tuple[str | None, Mapping[str, str]]:
    identity = shared_roots.resolve_conversation_root(os.environ)
    if identity is not None and identity.mapping_confirmed:
        return identity.current_session_id, os.environ
    roots = [
        session
        for session in session_activity.living_root_session_ids()
        if progress_history.checked(partial(snapshot.progress_sources, session), {})
    ]
    if len(roots) != 1:
        return None, os.environ
    (session,) = roots
    return session, {"CLAUDE_CODE_SESSION_ID": session}


@dataclasses.dataclass(frozen=True)
class _OverrunRegistration:
    common_dir: pathlib.Path
    branch: str | None
    pending: frozenset[str] | None = None


def _registered_overrun_lanes(
    report: Report, repositories: tuple[ConfiguredRepository, ...], assigned: progress_evidence.Assignments
) -> None:
    rows = [row for row in report.attention if row["kind"] == "time_overrun"]
    if not rows:
        return
    targets = {row["target"] for row in rows}
    scopes: dict[pathlib.Path, list[ConfiguredRepository]] = collections.defaultdict(list)
    for repo in repositories:
        if repo.key in targets:
            scopes[repo.common_dir].append(repo)

    try:
        registrations = lane_records.list_resources()
        incomplete = bool(registrations.get("errors"))
    except OSError, ValueError:
        registrations = {"records": []}
        incomplete = True
    uncertain: set[str] = set()
    matches: dict[tuple[str, str], list[tuple[pathlib.Path | None, dict[str, str | None]]]] = collections.defaultdict(list)
    worktrees: dict[pathlib.Path, _OverrunRegistration] = {}
    for entry in registrations["records"]:
        record = entry["record"]
        common = record.get("common_dir")
        if not isinstance(common, str) or not pathlib.Path(common).is_absolute():
            incomplete = True
            continue
        common_dir = pathlib.Path(common)
        candidates = scopes.get(common_dir, ())
        raw_branch = record.get("base_branch")
        branch = raw_branch if isinstance(raw_branch, str) and raw_branch else None
        raw_worktree = record.get("worktree")
        worktree = pathlib.Path(raw_worktree) if isinstance(raw_worktree, str) else None
        inactive = lane_records.recovered(record) or record.get("ready") is False
        if worktree is not None:
            worktrees[worktree] = _OverrunRegistration(common_dir, branch, frozenset() if inactive else None)
        if not candidates or inactive:
            continue
        eligible = {repo.key for repo in candidates if repo.branch is None or repo.branch == branch}
        if branch is None:
            uncertain.update(repo.key for repo in candidates if repo.branch is not None)
        if not eligible:
            continue
        try:
            pending = _registered_pending_wis(record)
            label = lane_records.display_lane(record)
            if not isinstance(label, str) or not label.strip():
                raise ValueError("表示するレーンの名がない")
        except OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError:
            uncertain.update(eligible)
            continue
        if worktree is not None:
            worktrees[worktree] = _OverrunRegistration(common_dir, branch, frozenset(pending))
        owner = record.get("session_id")
        indication = {"lane": label, "session_id": owner if isinstance(owner, str) else None, "state": "retained"}
        for target in eligible:
            for wi in pending:
                matches[target, wi].append((worktree, indication))

    by_target = {repo.key: repo for repo in repositories}
    for row in rows:
        target = row["target"]
        repo = by_target.get(target)
        active = [
            lane
            for lane in row["lanes"]
            if repo is None or _active_lane_matches_scope(repo, row["wi"], lane["session_id"], assigned, worktrees)
        ]
        shown = {lane["lane"] for lane in active}
        live_worktrees = {assigned.lane_worktrees.get((target, lane["session_id"])) for lane in active}
        for worktree, lane in sorted(matches[target, row["wi"]], key=lambda item: str(item[1]["lane"])):
            if lane["lane"] not in shown and (worktree is None or worktree not in live_worktrees):
                active.append(lane)
                shown.add(lane["lane"])
        row["lanes"] = active
        row["lane_assignment"] = (
            "assigned" if active else "unknown" if incomplete or target in uncertain or repo is None else "unassigned"
        )


def _registered_pending_wis(record: dict[str, Any]) -> set[str]:
    _require_wi_lists(record, "wis", "processed_wis")
    legacy = record.get("selection")
    if "wis" not in record and legacy is not None:
        if not isinstance(legacy, dict):
            raise ValueError("旧形式の選定記録を解釈できない")
        _require_wi_lists(legacy, "lane_wis", "processed_wis")
        if legacy.get("integrated") is True:
            return set()
    selection = lane_records.allocation(dict(record))
    if selection["integrated"]:
        return set()
    selected, processed = selection["lane_wis"], selection["processed_wis"]
    if any(not isinstance(wi, str) or not wi_layout.DATED_NAME.fullmatch(wi) for wi in (*selected, *processed)):
        raise ValueError("割当のWI名が正しくない")
    return set(selected) - set(processed)


def _require_wi_lists(record: dict[str, Any], *fields: str) -> None:
    if any(field in record and not isinstance(record[field], list) for field in fields):
        raise ValueError("割当のWIの記録はリストである必要がある")


def _active_lane_matches_scope(
    repo: ConfiguredRepository,
    wi: str,
    session_id: str,
    assigned: progress_evidence.Assignments,
    worktrees: Mapping[pathlib.Path, _OverrunRegistration],
) -> bool:
    worktree = assigned.lane_worktrees.get((repo.key, session_id))
    registration = worktrees.get(worktree) if worktree is not None else None
    if registration is None:
        return True
    return (
        registration.common_dir == repo.common_dir
        and (repo.branch is None or registration.branch is None or registration.branch == repo.branch)
        and (registration.pending is None or wi in registration.pending)
    )


def _report_queue_lock(report: Report, target: str | None, phase: str, error: git_sync_lock.RepoLockTimeoutError) -> None:
    facts: dict[str, Any] = {
        "code": status_resources.WI_QUEUE_LOCK_TIMEOUT,
        "phase": phase,
        "lock_wait_seconds": round(error.waited, 3),
        "lock_holder": error.holder,
    }
    reason = f"候補照会に必要な共有ロックが使用中。待機 {error.waited:.3f}秒、診断時の保持者: {error.holder}"
    if error.holder_operation is not None:
        facts["holder_operation"] = error.holder_operation
        reason += f"、操作 {error.holder_operation}"
    if error.holder_observed_seconds is not None:
        facts["holder_observed_seconds"] = round(error.holder_observed_seconds, 3)
        reason += f"、診断までの保持 {error.holder_observed_seconds:.3f}秒"
    report.unknown("wi_queue", reason, target, **facts)


def collect(
    private_notes: pathlib.Path,
    target: str | None,
    *,
    pull: bool,
    home: pathlib.Path,
    now: float,
    selection_files: tuple[pathlib.Path, ...] = (),
) -> Report:
    report = Report()
    if (state_paths.state_dir() / "services" / "agents-server" / loop_cgroup.SCOPE_FAILURE).is_file():
        report.issue(
            "scope_failed", description="systemd-run --user --scope -- true でユーザーのsystemdへの接続を確認してください"
        )
    checked_at = datetime.datetime.fromtimestamp(now, datetime.UTC)
    report.freshness.update(checked_at=checked_at.astimezone().isoformat(), wi_queue="unavailable")
    phase = "status_snapshot"
    try:
        progress = listing.status_snapshot(private_notes, target, pull=pull)
        pull = pull and progress.deferred_lock is None
        # 既定は読み取りだけ。同期した回だけリースを判定し、解放があれば読み直す。  # pyfltr: allow-comment
        if pull:
            phase = "lease_reconcile"
            if (released := lease.reconcile(private_notes, now=checked_at, observer=lease.observer())) and released.released:
                phase = "status_after_release"
                progress = listing.status_snapshot(private_notes, target, pull=False)
    except (ActionableError, OSError, ValueError, subprocess.CalledProcessError) as error:
        if isinstance(error, git_sync_lock.RepoLockTimeoutError):
            _report_queue_lock(report, target, phase, error)
        else:
            report.unknown("wi_queue", f"候補を取得できない（{type(error).__name__}）", target)
        _released_leftovers(report)
        _resources(report, now)
        return report
    if progress.deferred_lock is not None:
        reason, facts = _local_queue_lock_details(progress.deferred_lock)
        report.freshness.update(
            wi_queue=status_resources.WI_QUEUE_LOCAL_LOCK_DEFERRED,
            wi_queue_revision=progress.revision,
            wi_queue_lock={"reason": reason, **facts},
        )
    else:
        report.freshness["wi_queue"] = "pulled" if pull else "local"
    try:
        fetched = (private_notes / ".git/FETCH_HEAD").stat().st_mtime
    except OSError:
        fetched = None
    report.freshness["wi_fetch_at"] = (
        datetime.datetime.fromtimestamp(fetched).astimezone().isoformat() if fetched is not None else None
    )
    if not progress.registered:
        report.unknown("wi_queue", "登録対象を確認できない", target)
    session_id, env = _coordinator()
    assigned = (
        progress_evidence.assignments(session_id, progress, session_state.read_state(session_id), now, environment=env)
        if session_id
        else progress_evidence.Assignments(missing="オーケストレーターの会話を1つに決められない")
    )
    report.freshness["sessions"] = "live_projection" if assigned.complete else "partial"
    if not assigned.complete:
        report.unknown(
            "sessions",
            f"{assigned.missing}ため、レビューの未収束・引き継ぎ待ち・停滞・観測の担当を判定していない。"
            "対象ごとの担当の有無はレーンの登録で判定した。担当ごとの状態は`atk agents list`で確かめる",
        )
    report.priority_publications, unreadable = progress_findings.priority_publications(progress, assigned, selection_files)
    for path in unreadable:
        report.unknown("priority_publication", f"先行群の選定原本を確認する: {path}")
    processing_times = cache(progress_history.processing_times)
    owners = listing.OwnerView(checked_at)
    lane_rows, lanes_unknown = lane_presence.resources() if progress.repositories else ([], False)
    if lanes_unknown:
        for text in lane_presence.unreadable(lane_rows):
            report.unknown("lanes", text)
    for scope in progress.repositories:
        if scope.problem:
            report.unknown("wi_queue", scope.problem, scope.repository.key)
            continue
        observed = progress_findings.inspect_scope(scope, assigned, now, processing_times, lane_rows)
        _repository(report, scope, observed, assigned, now, owners)
    _registered_overrun_lanes(report, progress.registered, assigned)
    active_commands = progress_evidence_lifecycle.worktree_activity(assigned)
    _sessions(
        report,
        assigned,
        active_commands,
        now,
        filter_targets=frozenset(repo.key for repo in progress.registered) if target else None,
    )
    for key, problem in progress_evidence_lifecycle.publication_problems(progress, assigned):
        report.issue("publication_pending", key, description=problem)
    _versions(report, progress, home)
    if target:
        allowed = {repo.key for repo in progress.registered}
        report.attention[:] = [row for row in report.attention if "target" not in row or row["target"] in allowed]
        report.unconfirmed[:] = [
            row for row in report.unconfirmed if "target" not in row or row["target"] in (allowed | {target})
        ]
    _released_leftovers(report)
    _resources(report, now)
    return report


_LABELS = {
    "scope_failed": "agents_serverをprocess-loopのサービスから分離できません。",
    "repository_unassigned": "対象の担当なし",
    "lane_capacity_idle": "追加で配分できるレーンあり",
    "lane_underfilled": "レーンのWIが少なく着手可能なWIが待っている",
    "observation_unassigned": "反映後の観測担当なし",
    "observation_deadline": "反映後の観測の確認期限",
    "time_overrun": "見込み超過",
    "integrated_not_published": "統合済み・未公開",
    "review_unresolved": "実行レビュー未収束",
    "handoff_pending": "完了返却・引き継ぎ待ち",
    "lane_stalled": "レーン停滞",
    "publication_pending": "公開・反映待ち",
    "published_version_mismatch": "自動更新が当てた版と稼働中のバージョンが不一致",
    "cpu_saturated": "CPUの負荷が高い",
    "verification_saturated": "検証枠が飽和",
    "released_delegate_leftover": "解放後も残る委譲先のCLI",
    "processing_long": "着手から長い処理中（続けるか戻すかを判断する）",
    "processing_unknown": "所有者の生死を判定できない処理中（続けるか戻すかを判断する）",
    "recheck_repeated": "再確認の待ち直しが続く（待ち続けるか取り下げるかを判断する）",
}


def format_text(report: Report) -> str:
    lines = []
    if report.priority_publications:
        lines.append("先行公開:")
        for row in report.priority_publications:
            stage = progress_findings.PRIORITY_PUBLICATION_STAGES[row["stage"]]
            lines.append(f"- {row['target']} ({row['branch']}) {row['lane']} {row['wi']}: {stage}。{row['next_action']}")
    lines.append(f"要対応: {len(report.attention)}件")
    for item in report.attention:
        detail = " ".join(str(item[key]) for key in ("target", "wi", "session_id", "service", "description") if key in item)
        if item["kind"] == "time_overrun":
            lanes = ", ".join(
                f"{lane['lane']}（保持登録・稼働未確認）" if lane.get("state") == "retained" else lane["lane"]
                for lane in item["lanes"]
            )
            if not lanes:
                lanes = "レーンなし" if item.get("lane_assignment") == "unassigned" else "レーン未確認"
            detail += f"（経過{item['elapsed_seconds']}秒、中央値{item['median_seconds']}秒、{lanes}）"
        elif item["kind"] == "observation_deadline":
            reason = {
                "expired": "期限に到達。観測の結果を確かめ、必要なら代替の観測へ進む",
                "missing": "未記録。観測担当と確認期限を記録する",
                "invalid": "記録が不正。再開記録の確認期限を時差付きISO 8601で記録する",
            }[item["reason"]]
            detail += f"（{reason}）"
        elif item["kind"] == "lane_capacity_idle":
            count = len(item["wis"])
            detail += f"（空き{item['available']}レーンへ割り当てられるWI {count}件。1レーン8〜12件を目安にまとめて始める）"
        elif item["kind"] == "lane_underfilled":
            sizes = "・".join(map(str, item["lane_wis"]))
            detail += f"（通常のレーンのWI {sizes}件、待ち{item['waiting']}件。既存レーンへの合流かまとめ直しを判断する）"
        elif item["kind"] in {"processing_long", "processing_unknown"}:
            elapsed = listing.format_elapsed(int(item["elapsed_seconds"]))
            detail += f"（所有者 {item['owner_kind']}@{item['place']}、判定{item['owner_status']}、経過{elapsed}）"
        elif item["kind"] == "recheck_repeated":
            detail += f"（待ち直し{item['rechecks']}回）"
        lines.append(f"- {_LABELS[item['kind']]} {detail}".rstrip())
    if report.freshness.get("wi_queue") == status_resources.WI_QUEUE_LOCAL_LOCK_DEFERRED:
        lines.append(f"WIキュー: 共有ロック中のため、ローカルの確定記録 {report.freshness['wi_queue_revision']} を参考表示。")
        if fetched := report.freshness.get("wi_fetch_at"):
            lines.append(
                f"Gitの最終fetch: {display_time.format_display_iso(fetched, seconds=True)}（確定記録の更新時刻とは別）"
            )
    lines.append("リポジトリ・系統:")
    for row in report.repositories:
        line = f"- {row['line'] or row['target'] + ': 区分とレーン数は未確認'}"
        if row["lane_wis"]:
            line += f"（通常のレーンのWI {'・'.join(map(str, row['lane_wis']))}件）"
        lines.append(line)
    lines.append(
        f"レーン{len(report.lanes)}件、委譲{len(report.sessions)}件。確認: "
        f"{display_time.format_display_iso(report.freshness['checked_at'], seconds=True)}"
    )
    if (resources := report.freshness.get("verification")) is not None:
        lines.append(f"共有検証枠: 使用{resources['occupied']}/{resources['slots']}、待機{resources['waiting']}件")
    if report.unconfirmed:
        lines.append(f"未確認: {len(report.unconfirmed)}件")
        lines.extend(f"- {item.get('target', item['source'])}: {item['reason']}" for item in report.unconfirmed)
    return "\n".join(lines)


def _local_queue_lock_details(error: RepoLockTimeoutError) -> tuple[str, dict[str, Any]]:
    waited = error.waited
    holder = error.holder
    facts = {
        "code": "repo_lock_timeout",
        "phase": "status_snapshot",
        "lock_wait_seconds": round(waited, 3),
        "lock_holder": holder,
    }
    reason = f"候補照会に必要な共有ロックが使用中。待機 {waited:.3f}秒、診断時の保持者: {holder}"
    if (operation := getattr(error, "holder_operation", None)) is not None:
        facts["holder_operation"] = operation
        reason += f"、操作 {operation}"
    if (held_seconds := getattr(error, "holder_observed_seconds", None)) is not None:
        facts["holder_observed_seconds"] = round(held_seconds, 3)
        reason += f"、診断までの保持 {held_seconds:.3f}秒"
    return reason, facts


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--target-repo", help="照会するリポジトリのローカルパスまたはremote URL。既定は全登録対象")
    parser.add_argument("--pull", action="store_true", help="候補の取得前にprivate-notesを同期する")
    parser.add_argument("--json", action="store_true", help="エージェント環境でなくてもJSONで出力する")
    parser.add_argument(
        "--selection-file",
        action="append",
        type=pathlib.Path,
        default=[],
        metavar="PATH",
        help="先行公開を確認する選定原本のパス。複数の対象では繰り返し指定できる。",
    )


def run(args: argparse.Namespace, *, home: pathlib.Path, now: float) -> int:
    from agent_toolkit._common import private_notes

    target = resolve_repo_id(args.target_repo) if args.target_repo else None
    report = collect(
        private_notes.default_private_notes(home),
        target,
        pull=args.pull,
        home=home,
        now=now,
        selection_files=tuple(args.selection_file),
    )
    print(
        json.dumps(dataclasses.asdict(report), ensure_ascii=False, separators=(",", ":"))
        if args.json or is_agent_environment()
        else format_text(report)
    )
    return 0 if report.freshness["wi_queue"] != "unavailable" else 1
