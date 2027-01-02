import argparse
import dataclasses
import datetime
import json
import pathlib
import subprocess
import sys
from collections.abc import Callable, Collection
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._atk import config as _config
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filters as _wi_filters
from agent_toolkit._atk.wi import lease_owner as _lease_owner
from agent_toolkit._atk.wi import readiness as _wi_readiness
from agent_toolkit._atk.wi import uwi_scan as _wi_uwi_scan
from agent_toolkit._atk.wi.constants import (
    SURPLUS_SOURCE,
    WI_PRIORITIES,
    WI_PROCESSABLE_STATES,
    WI_STATE_PROCESSING,
    WI_STATES,
    WI_TYPE_UWI,
    Priority,
    is_confirm_plan,
    is_detailed,
    priority_field,
    priority_of,
)
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.formatters import body_summary, parse_source, uwi_body_summary
from agent_toolkit._atk.wi.frontmatter import is_observation
from agent_toolkit._atk.wi.readiness import ReadinessResult
from agent_toolkit._atk.wi.repo import resolve_repo_id
from agent_toolkit._common.next_action import ActionableError, exception_guidance
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command
from agent_toolkit._git import remote as _git_remote
from agent_toolkit._plan import selection as _plan_selection
lazy from agent_toolkit._atk import place as _place
lazy from agent_toolkit._atk.loop_state import publication_scope as _publication_scope
lazy from agent_toolkit._atk.wi import assignments
lazy from agent_toolkit._atk.wi import lease as _lease
lazy from agent_toolkit._atk.wi import unattended_returns as _unattended_returns

UNASSIGNED = "未割当"
RESUME = "再開"
TOGETHER = "一括着手可"
WAITING = "先行の処理待ち"
IN_LANE = "レーンに割り当て済み"
ELSEWHERE = "他のセッションが処理中"
PUBLISHER_WAIT = "公開担当の取り込み待ち"
DIVISIONS = (UNASSIGNED, RESUME, TOGETHER, WAITING, IN_LANE, ELSEWHERE, PUBLISHER_WAIT)
BESIDES = (RESUME, TOGETHER, WAITING, ELSEWHERE, PUBLISHER_WAIT)
UNSELECTED = (UNASSIGNED, RESUME, TOGETHER, WAITING)


@dataclasses.dataclass(frozen=True)
class Divisions:
    of: dict[str, str]

    def names(self, division: str) -> list[str]:
        return sorted(name for name, value in self.of.items() if value == division)

    def count(self, division: str) -> int:
        return sum(value == division for value in self.of.values())

    def counts(self) -> dict[str, int]:
        return {division: self.count(division) for division in DIVISIONS}

    @property
    def empty(self) -> bool:
        return not self.of

    def text(self) -> str:
        return "、".join(f"{division}{count}件" for division, count in self.counts().items() if count or division == UNASSIGNED)


def idle_repositories(count: int, *, others: bool) -> str:
    return f"{'ほか' if others else '全'}{count}リポジトリは未割当0件・稼働なし（ブランチごとに数える）"


def responsible_here(repo: str) -> bool:
    """公開担当を読めない時は、待ちを見落とさないよう担当に含める。 pyfltr: allow-comment(判断の理由)"""
    try:
        return _publication_scope.responsible(repo)
    except OSError, ValueError:
        return True


def publishable_here(repo: str) -> bool:
    try:
        return responsible_here(repo) and _publication_scope.merge_queue_of(repo) is None
    except _publication_scope.UndecidedTargetError:
        return False
    except OSError, ValueError, subprocess.SubprocessError:
        return True


class _Indeterminate(TypedDict):
    status: Literal["indeterminate"]
    reason: Literal["target-commit-missing", "local-worktree-unavailable", "history-unavailable"]


class _Notice(TypedDict):
    status: Literal["notice"]
    old_commit_count: int
    later_commit_count: int


class _Current(TypedDict):
    status: Literal["current"]
    later_commit_count: int


type Staleness = _Indeterminate | _Notice | _Current


class CandidateRecord(TypedDict):
    filename: str
    state: str
    type: str | None
    target_repo: str
    target_branch: NotRequired[str]
    ready: bool
    blocked_reason: str | None
    prerequisites: tuple[str, ...]
    source: str | None
    detailed: bool
    confirm_plan: bool
    depends_on: object
    has_merge_branch: bool
    priority: NotRequired[Priority]
    merge_branch: str | None
    summary: str
    body: str
    staleness: Staleness


def is_surplus_candidate(text: str, kind: str | None = None) -> bool:
    return parse_source(text) == SURPLUS_SOURCE and text_priority(text, kind) != "high"


@dataclasses.dataclass(frozen=True)
class RepositorySnapshot:
    repository: _config.ConfiguredRepository
    entries: tuple[_wi_entries.EntryRecord, ...]
    readiness: ReadinessResult
    private_notes: pathlib.Path
    problem: str | None = None
    revision: str | None = None

    @property
    def candidates(self) -> tuple[_wi_entries.EntryRecord, ...]:
        return selection_candidates(self.entries, self.readiness)

    @property
    def surplus_wis(self) -> frozenset[str]:
        marked = {path.name for path, _repo, text, _state, kind in self.entries if is_surplus_candidate(text, kind)}
        return assignments.remaining_wis(surplus_only=True) | marked

    def _limit(self, counted: Callable[[str], bool]) -> int:
        return max(
            1,
            _plan_selection.lane_bound(
                sum(
                    counted(path.name)
                    and not is_observation(metadata)
                    and not (state == WI_STATE_PROCESSING and _lease_owner.held_elsewhere(metadata))
                    for path, _repo, text, state, _kind in self.candidates
                    for metadata, _body in [parse_frontmatter(text) or ({}, "")]
                )
            ),
        )

    @property
    def lane_limit(self) -> int:
        """余り枠のレーンとは別に数え、通常のWIを枠の解除まで待たせない。 pyfltr: allow-comment(判断の理由)"""
        surplus = self.surplus_wis
        return self._limit(lambda name: name not in surplus)

    def surplus_lane_limit(self, requested: Collection[str] = ()) -> int:
        return self._limit((self.surplus_wis | set(requested)).__contains__)

    def divisions(
        self,
        assigned: Collection[str],
        supervisor_id: str | None,
        *,
        publishable: Callable[[str], bool] = publishable_here,
    ) -> Divisions:
        ready = set(self.readiness.ready)
        together = set(self.readiness.startable_together)
        here = None
        allowed: bool | None = None
        result: dict[str, str] = {}
        for path, _repo, text, state, kind in self.candidates:
            metadata = (parse_frontmatter(text) or ({}, ""))[0]
            if _wi_filters.merge_branch(kind, metadata) is not None:
                if allowed is None:
                    allowed = publishable(self.repository.repo_id)
                if not allowed:
                    result[path.name] = PUBLISHER_WAIT
                    continue
            holder = _lease_owner.holder_of(metadata) if state == WI_STATE_PROCESSING else None
            if path.name in assigned:
                result[path.name] = IN_LANE
            elif holder is not None and not held_by_supervisor(holder, supervisor_id, here := here or _place.current()):
                result[path.name] = ELSEWHERE
            elif path.name not in ready:
                result[path.name] = TOGETHER if path.name in together else WAITING
            else:
                result[path.name] = RESUME if state == WI_STATE_PROCESSING else UNASSIGNED
        return Divisions(result)

    def candidate_records(self) -> list[CandidateRecord]:
        now = datetime.datetime.now(datetime.UTC)
        branch = self.repository.branch
        prerequisites = dict(self.readiness.internal_prerequisites)
        base = "HEAD" if branch is None else f"refs/remotes/origin/{branch}"
        return [
            {
                "filename": path.name,
                "state": state,
                "type": kind,
                "target_repo": repo_id,
                **({} if branch is None else {"target_branch": branch}),
                "ready": state in WI_PROCESSABLE_STATES and path.name in self.readiness.ready,
                "blocked_reason": self.readiness.blocked_reasons.get(path.name),
                "prerequisites": prerequisites.get(path.name, ()),
                "source": parse_source(text),
                "detailed": is_detailed(metadata),
                "confirm_plan": is_confirm_plan(metadata),
                "depends_on": metadata.get("depends_on", []),
                "has_merge_branch": merge_branch is not None,
                "merge_branch": merge_branch,
                **priority_field(metadata, kind),
                "summary": uwi_body_summary(text, sys.maxsize) if kind == WI_TYPE_UWI else body_summary(text, sys.maxsize),
                "body": text,
                "staleness": staleness(text, self.repository.worktree, now, base=base),
            }
            for path, repo_id, text, state, kind in self.candidates
            for metadata, _body in [parse_frontmatter(text) or ({}, "")]
            for merge_branch in [_wi_filters.merge_branch(kind, metadata)]
        ]


def held_by_supervisor(holder: _lease_owner.Holder, supervisor_id: str | None, here: _place.Place) -> bool:
    return (holder.place.same(here) and holder.session == supervisor_id) or (
        supervisor_id is not None and _lease.inherited(holder, (supervisor_id,))
    )


def text_priority(text: str, kind: str | None) -> Priority:
    return priority_of((parse_frontmatter(text) or ({}, ""))[0], kind)


def selection_candidates(
    entries: tuple[_wi_entries.EntryRecord, ...], readiness: ReadinessResult
) -> tuple[_wi_entries.EntryRecord, ...]:
    names = {*readiness.ready, *readiness.internal_dependency_waits}
    unique: dict[tuple[str, str], _wi_entries.EntryRecord] = {}
    for entry in entries:
        path, repo, text, state, kind = entry
        if state not in WI_PROCESSABLE_STATES or path.name not in names:
            continue
        if kind == WI_TYPE_UWI and not (
            _wi_uwi_scan.has_pending_user_post(text)
            or _wi_uwi_scan.reply_unfinished(state, (parse_frontmatter(text) or ({}, ""))[0], text)
        ):
            continue
        unique.setdefault((repo, path.name), entry)
    return tuple(
        sorted(
            unique.values(),
            key=lambda entry: (WI_PRIORITIES.index(text_priority(entry[2], entry[4])), entry[0].name, entry[1] or ""),
        )
    )


def selection_names(entries: tuple[_wi_entries.EntryRecord, ...], readiness: ReadinessResult) -> set[str]:
    return {entry[0].name for entry in selection_candidates(entries, readiness)}


def configured_repo_snapshot(
    private_notes: pathlib.Path,
    repositories: tuple[_config.ConfiguredRepository, ...] | None = None,
    *,
    entries: tuple[_wi_entries.EntryRecord, ...] | None = None,
    branch_settings: _wi_branches.Registry | None = None,
    partial_results: bool = False,
    now: datetime.datetime | None = None,
) -> tuple[RepositorySnapshot, ...]:
    targets = _config.resolve_configured_repositories() if repositories is None else repositories
    if not targets:
        return ()
    snapshot = (
        tuple(_wi_entries.iter_entries(private_notes, WI_STATES, None, archive_states=())) if entries is None else entries
    )

    if branch_settings is None:
        branch_settings = _wi_branches.registry() if any(repository.branch is not None for repository in targets) else {}
    results = []
    cache: dict[str, str | None] = {}
    by_repo: dict[str, list[_wi_entries.EntryRecord]] = {}
    for entry in snapshot:
        by_repo.setdefault(_git_remote.canonical_repo(entry[1], cache) or entry[1], []).append(entry)
    without_broken = tuple(entry for entry in snapshot if entry[4] is not None)
    prepared: _wi_readiness.PreparedQueue | None = None
    for index, repository in enumerate(targets):
        try:
            key = _git_remote.canonical_repo(repository.repo_id, cache) or repository.repo_id
            entries_for_target = configured_entries(
                snapshot if not index else tuple(by_repo.get(key, ())), repository, branch_settings, include_broken=index == 0
            )
            if prepared is None:
                prepared = _wi_readiness.prepare_queue(
                    private_notes, without_broken if index else snapshot, branch_settings, cache, by_repository=True
                )
            current = prepared
            if not index and len(without_broken) != len(snapshot):
                prepared = None
            readiness = _wi_readiness.calculate_readiness(
                private_notes,
                repository.repo_id,
                snapshot=current,
                resolver_cache=cache,
                branch_settings=branch_settings,
                target_branch=repository.branch,
                now=now,
            )
        except (OSError, ValueError, ActionableError) as error:
            if not partial_results:
                raise
            results.append(RepositorySnapshot(repository, (), ReadinessResult(), private_notes, exception_guidance(error)))
        else:
            results.append(RepositorySnapshot(repository, entries_for_target, readiness, private_notes))
    return tuple(results)


def configured_entries(
    entries: tuple[_wi_entries.EntryRecord, ...],
    repository: _config.ConfiguredRepository,
    branch_settings: _wi_branches.Registry,
    *,
    include_broken: bool,
) -> tuple[_wi_entries.EntryRecord, ...]:
    matcher = _wi_filters.TargetRepoMatcher(repository.repo_id)
    return tuple(
        entry
        for entry in entries
        if (entry[4] is None and include_broken)
        or (
            matcher.matches(entry[1])
            and (
                repository.branch is None
                or _wi_branches.matches(entry[2], repository.repo_id, repository.branch, branch_settings)
            )
        )
    )


def staleness(text: str, local_worktree: pathlib.Path | None, now: datetime.datetime, *, base: str = "HEAD") -> Staleness:
    parsed = parse_frontmatter(text)
    target_commit = parsed[0].get("target_commit") if parsed is not None else None
    if not isinstance(target_commit, str) or not target_commit:
        return {"status": "indeterminate", "reason": "target-commit-missing"}
    if local_worktree is None:
        return {"status": "indeterminate", "reason": "local-worktree-unavailable"}
    result = _git_command.run(
        ["-C", str(local_worktree), "rev-list", "--format=%ct", "--no-commit-header", f"{target_commit}..{base}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return {"status": "indeterminate", "reason": "history-unavailable"}
    timestamps = [int(line) for line in result.stdout.splitlines() if line.isdigit()]
    cutoff = int((now - datetime.timedelta(hours=12)).timestamp())
    old_count = sum(timestamp <= cutoff for timestamp in timestamps)
    if old_count:
        return {"status": "notice", "old_commit_count": old_count, "later_commit_count": len(timestamps)}
    return {"status": "current", "later_commit_count": len(timestamps)}


def print_candidates(snapshots: tuple[RepositorySnapshot, ...]) -> None:
    records = [record for snapshot in snapshots for record in snapshot.candidate_records()]
    if not records:
        targets = "、".join(
            f"{item.repository.repo_id}（{item.repository.branch or 'ブランチ指定なし'}）" for item in snapshots
        )
        reason = (
            f"{targets}の選定候補は0件（着手可能または同じ対象内で依存する候補なし）"
            if targets
            else "選定の対象リポジトリがない"
        )
        print(f"{_outcome.INFO_PREFIX}{reason}", file=sys.stderr)
    for record in sorted(records, key=lambda row: (WI_PRIORITIES.index(row.get("priority", "normal")), row["filename"])):
        public = {key: value for key, value in record.items() if key != "body"}
        print(json.dumps(public, ensure_ascii=False, separators=(",", ":")))
    _unattended_returns.warn(snapshots, frozenset().union(*(assignments.lane_wis() or {}).values()))


def validate_candidate_branch(args: argparse.Namespace) -> None:
    branch = getattr(args, "target_branch", None)
    if branch is None:
        return
    targets = args.target_repo if isinstance(args.target_repo, list) else [args.target_repo] if args.target_repo else []
    repos = tuple(dict.fromkeys(resolve_repo_id(target) for target in targets))
    if len(repos) != 1:
        args.subparser.error("--selection-candidatesでブランチを指定するには対象リポジトリを1つ指定する")
        return
    repo = repos[0]
    if branch == _wi_branches.AUTO:
        return
    settings = _wi_branches.registry().get(repo)
    if settings is None:
        raise ActionableError(
            Check.MISTAKE.explain(f"{repo}はブランチを登録していないため、明示されたブランチ {branch} の候補を取得できない"),
            next_action="ブランチの登録なしとして取得するには --target-branch=auto を使うか、ブランチの指定を外して再実行する",
        )
    if branch not in settings.branches:
        raise ActionableError(
            Check.MISTAKE.explain(
                f"{repo}に候補取得のブランチ {branch} が登録されていない（登録済み: {', '.join(settings.branches)}）"
            ),
            next_action="登録済みのブランチを指定するか、対象worktreeを指定して --target-branch=auto で再実行する",
        )
