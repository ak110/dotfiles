import argparse
import dataclasses
import datetime
import json
import pathlib
import sys
from collections.abc import Callable, Collection
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._atk import config as _config
from agent_toolkit._atk import config_repositories
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import deferred_merge
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filters as _wi_filters
from agent_toolkit._atk.wi import lease_owner as _lease_owner
from agent_toolkit._atk.wi import readiness as _wi_readiness
from agent_toolkit._atk.wi import uwi_scan as _wi_uwi_scan
from agent_toolkit._atk.wi.constants import (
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
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command
from agent_toolkit._plan import selection as _plan_selection
lazy from agent_toolkit._atk import place as _place
lazy from agent_toolkit._atk.loop import publication_scope as _publication_scope
lazy from agent_toolkit._atk.wi import lease as _lease

UNASSIGNED = "未割当"
RESUME = "再開"
TOGETHER = "一括着手可"
WAITING = "先行の処理待ち"
IN_LANE = "レーンに割り当て済み"
ELSEWHERE = "他のセッションが処理中"
PUBLISHER_WAIT = "公開担当の取り込み待ち"
DIVISIONS = (UNASSIGNED, RESUME, TOGETHER, WAITING, IN_LANE, ELSEWHERE, PUBLISHER_WAIT)
"""WIの区分。process-loopの選定の表と、件数を出すコマンド・画面は、この名前と順でこの区分だけを数える。

pyfltr: allow-comment
"""
UNSELECTED = (UNASSIGNED, RESUME, TOGETHER, WAITING)
"""選定の表に並べる、オーケストレーターがまだ割り当てていない区分。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Divisions:
    """候補のWIの区分（ファイル名から区分の名前）。  pyfltr: allow-comment"""

    of: dict[str, str]

    def names(self, division: str) -> list[str]:
        return sorted(name for name, value in self.of.items() if value == division)

    def count(self, division: str) -> int:
        return sum(value == division for value in self.of.values())

    def counts(self) -> dict[str, int]:
        return {division: self.count(division) for division in DIVISIONS}

    def text(self) -> str:
        """未割当は0件でも出し、ほかの区分は1件以上の時だけ出す。  pyfltr: allow-comment"""
        return "、".join(f"{division}{count}件" for division, count in self.counts().items() if count or division == UNASSIGNED)


def publishable_here(repo: str) -> bool:
    """この場所のprocess-loopがマージ用AWIを取り込むか。公開担当を読めない時は、取り込み待ちを見落とさないよう取り込む側に数える。

    pyfltr: allow-comment
    """
    try:
        return _publication_scope.responsible(repo)
    except OSError, ValueError:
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
        return tuple(
            entry
            for entry in selection_candidates(self.entries, self.readiness)
            if not deferred_merge.obsolete(
                self.repository.worktree, entry[2], entry[3], entry[4], base_branch=self.repository.branch
            )
        )

    @property
    def has_work(self) -> bool:
        return bool(self.candidates or self.readiness.actionable_count)

    @property
    def lane_limit(self) -> int:
        """この場所のレーンの上限。別の場所が持つ処理中は、その場所のレーンが扱うため数えない。公開後の確認もレーンへ割り当てないため数えない。

        候補が0件でも統合先全体の修正などに1本は使えるよう、下限を1とする。`atk lane create`も同じ値で作る。
        pyfltr: allow-comment
        """
        return max(
            1,
            _plan_selection.lane_bound(
                sum(
                    not is_observation(metadata)
                    and not (state == WI_STATE_PROCESSING and _lease_owner.held_elsewhere(metadata))
                    for _path, _repo, text, state, _kind in self.candidates
                    for metadata, _body in [parse_frontmatter(text) or ({}, "")]
                )
            ),
        )

    def divisions(
        self,
        assigned: Collection[str],
        supervisor_id: str | None,
        *,
        publishable: Callable[[str], bool] = publishable_here,
    ) -> Divisions:
        """候補のWIを区分に分ける。

        `assigned`はこの場所のレーンに割り当てたWI、`supervisor_id`はこの場所のスーパーバイザーの会話である。
        処理中のWIは、この場所のスーパーバイザーが持つか引き継ぐ時（`lease.inherited`）と所有の記録がない時だけ再開とし、
        ほかは他のセッションが処理中とする。
        pyfltr: allow-comment
        """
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
            elif (
                holder is not None
                and (not holder.place.same(here := here or _place.current()) or holder.session != supervisor_id)
                and not (supervisor_id is not None and _lease.inherited(holder, (supervisor_id,)))
            ):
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


def text_priority(text: str, kind: str | None) -> Priority:
    return priority_of((parse_frontmatter(text) or ({}, ""))[0], kind)


def selection_candidates(
    entries: tuple[_wi_entries.EntryRecord, ...], readiness: ReadinessResult
) -> tuple[_wi_entries.EntryRecord, ...]:
    """候補を優先度の順に並べ、同じ優先度では古い順にする。  pyfltr: allow-comment"""
    names = {*readiness.ready, *readiness.internal_dependency_waits}
    unique: dict[tuple[str, str], _wi_entries.EntryRecord] = {}
    for entry in entries:
        path, repo, text, state, kind = entry
        if state not in WI_PROCESSABLE_STATES or path.name not in names:
            continue
        if kind == WI_TYPE_UWI and not _wi_uwi_scan.has_pending_user_post(text):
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
    snapshot = tuple(_wi_entries.iter_entries(private_notes, WI_STATES, None)) if entries is None else entries

    if branch_settings is None:
        branch_settings = _wi_branches.registry() if any(repository.branch is not None for repository in targets) else {}
    results = []
    without_broken = tuple(entry for entry in snapshot if entry[4] is not None) if len(targets) > 1 else snapshot
    for index, repository in enumerate(targets):
        try:
            entries_for_target = configured_entries(snapshot, repository, branch_settings, include_broken=index == 0)
            readiness = _wi_readiness.calculate_readiness(
                private_notes,
                repository.repo_id,
                snapshot=without_broken if index else snapshot,
                branch_settings=branch_settings,
                target_branch=repository.branch,
                now=now,
            )
        except (OSError, ValueError, ActionableError) as error:
            if not partial_results:
                raise
            results.append(RepositorySnapshot(repository, (), ReadinessResult(), private_notes, type(error).__name__))
        else:
            results.append(RepositorySnapshot(repository, entries_for_target, readiness, private_notes))
    return tuple(results)


def selection_target(worktree: pathlib.Path) -> _config.ConfiguredRepository:
    location = config_repositories.locate(worktree)
    if location is None:
        raise ValueError(f"候補の対象worktreeを解決できない: {worktree}")
    try:
        branch = _wi_branches.resolve_filter(_wi_branches.AUTO, location.repo_id, worktree, _wi_branches.registry())
    except _wi_branches.WebInputError as error:
        # pyfltr: allow-comment 選定の検査には系統を指定する引数がないため、対象の作業ツリーで系統を選ばせる。
        raise _wi_branches.WebInputError(
            error.reason,
            next_action=(
                "登録した系統のブランチを追跡する作業ツリー（`git worktree add <パス> -b <名前> --track origin/<系統>`など）を"
                "対象worktree（pick-wi-checkの`--work-dir`）に指定して再実行する"
            ),
        ) from error
    return _config.ConfiguredRepository(location.repo_id, location.worktree, location.common_dir, branch)


def selection_snapshot(private_notes: pathlib.Path, worktree: pathlib.Path) -> RepositorySnapshot:
    return configured_repo_snapshot(private_notes, (selection_target(worktree),))[0]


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
    """target_commit以後に12時間以上経過したcommitがあるかを返す。  pyfltr: allow-comment

    `base`は比較先のrevisionで、系統を持つ項目ではその系統のリモートブランチを渡す。

    履歴は項目の`target_repo`に対応するローカル作業ツリーで調べる。
    frontmatterの`target_repo`は正規化リモートURLであり`git -C`へ渡せないため、引数を作業ツリーのパスに限る。
    対応する作業ツリーがない場合は`git`を起動せず`local-worktree-unavailable`を返し、
    作業ツリーで`git rev-list`が失敗した場合（`target_commit`が履歴にない場合など）の`history-unavailable`と区別する。
    """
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
        targets = "、".join(f"{item.repository.repo_id}（{item.repository.branch or '系統指定なし'}）" for item in snapshots)
        reason = (
            f"{targets}の選定候補は0件（着手可能または同じ対象内で依存する候補なし）"
            if targets
            else "選定の対象リポジトリがない"
        )
        print(f"{_outcome.INFO_PREFIX}{reason}", file=sys.stderr)
    for record in sorted(records, key=lambda row: (WI_PRIORITIES.index(row.get("priority", "normal")), row["filename"])):
        public = {key: value for key, value in record.items() if key != "body"}
        print(json.dumps(public, ensure_ascii=False, separators=(",", ":")))


def validate_candidate_branch(args: argparse.Namespace) -> None:
    branch = getattr(args, "target_branch", None)
    if branch is None:
        return
    targets = args.target_repo if isinstance(args.target_repo, list) else [args.target_repo] if args.target_repo else []
    repos = tuple(dict.fromkeys(resolve_repo_id(target) for target in targets))
    if len(repos) != 1:
        args.subparser.error("--selection-candidatesで系統を指定するには対象リポジトリを1つ指定する")
        return
    repo = repos[0]
    if branch == _wi_branches.AUTO:
        return
    settings = _wi_branches.registry().get(repo)
    if settings is None:
        raise ActionableError(
            Check.MISTAKE.explain(f"{repo}は系統を登録していないため、明示された系統 {branch} の候補を取得できない"),
            next_action="無系統として取得するには --target-branch=auto を使うか、系統の指定を外して再実行する",
        )
    if branch not in settings.branches:
        raise ActionableError(
            Check.MISTAKE.explain(
                f"{repo}に候補取得の系統 {branch} が登録されていない（登録済み: {', '.join(settings.branches)}）"
            ),
            next_action="登録済みの系統を指定するか、対象worktreeを指定して --target-branch=auto で再実行する",
        )
