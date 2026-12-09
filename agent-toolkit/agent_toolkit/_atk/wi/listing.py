import argparse
import contextlib
import dataclasses
import datetime
import json
import pathlib
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping

from agent_toolkit._atk import config as _config
from agent_toolkit._atk import config_repositories, lane_records
from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.git_sync import has_remote
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filters as _wi_filters
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import observation_record as _wi_observation
from agent_toolkit._atk.wi import progress_source as _progress_source
from agent_toolkit._atk.wi import readiness as _wi_readiness
from agent_toolkit._atk.wi import snapshot as _wi_snapshot
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi_scan as _wi_uwi_scan
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.constants import (
    OBSERVATION_ONLY_RESUME_LINE,
    WI_COOLDOWN_REASON_KEY,
    WI_COOLDOWN_RECHECK_KEY,
    WI_PROCESSABLE_STATES,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATES,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
    WI_TYPES,
    is_detailed,
)
from agent_toolkit._atk.wi.entry_text import EntryTexts, parse_frontmatter
from agent_toolkit._atk.wi.formatters import (
    NewWorkItem,
    body_summary,
    display_width,
    parse_source,
    parse_target_repo,
    target_repo_budget,
    truncate_target_repo,
    uwi_body_summary,
)
from agent_toolkit._atk.wi.frontmatter import has_merge_branch
from agent_toolkit._atk.wi.readiness import ReadinessResult
from agent_toolkit._atk.wi.repo import resolve_local_worktree, resolve_repo_id
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as _git_command
from agent_toolkit._plan import selection as _plan_selection

_DISPLAY_REASONS = {"dependency-unmet-internal": "blocked", "dependency-unmet-external": "blocked"}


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
    def has_work(self) -> bool:
        return bool(self.candidates or self.readiness.actionable_count)

    @property
    def lane_limit(self) -> int:
        return _plan_selection.lane_bound(len(self.candidates))

    def candidate_records(self) -> list[dict[str, object]]:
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
                "depends_on": metadata.get("depends_on", []),
                "summary": uwi_body_summary(text, sys.maxsize) if kind == WI_TYPE_UWI else body_summary(text, sys.maxsize),
                "body": text,
                "staleness": _staleness(text, self.repository.worktree, now, base=base),
            }
            for path, repo_id, text, state, kind in self.candidates
            for metadata, body in [parse_frontmatter(text) or ({}, "")]
        ]


def selection_candidates(
    entries: tuple[_wi_entries.EntryRecord, ...], readiness: ReadinessResult
) -> tuple[_wi_entries.EntryRecord, ...]:
    names = {*readiness.ready, *readiness.internal_dependency_waits}
    unique: dict[tuple[str, str], _wi_entries.EntryRecord] = {}
    for entry in entries:
        path, repo, text, state, kind = entry
        if state not in WI_PROCESSABLE_STATES or path.name not in names:
            continue
        if kind == WI_TYPE_UWI and not _wi_uwi_scan.is_uwi_answered(text):
            continue
        unique.setdefault((repo, path.name), entry)
    return tuple(unique.values())


def configured_repo_snapshot(
    private_notes: pathlib.Path,
    repositories: tuple[_config.ConfiguredRepository, ...] | None = None,
    *,
    entries: tuple[_wi_entries.EntryRecord, ...] | None = None,
    branch_settings: _wi_branches.Registry | None = None,
    partial_results: bool = False,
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
            entries_for_target = _configured_entries(snapshot, repository, branch_settings, include_broken=index == 0)
            readiness = _wi_readiness.calculate_readiness(
                private_notes,
                repository.repo_id,
                snapshot=without_broken if index else snapshot,
                branch_settings=branch_settings,
                target_branch=repository.branch,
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
        # pyfltr: allow-comment 選定の検査には系統を指定する引数が無いため、対象の作業ツリーで系統を選ばせる。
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


def _configured_entries(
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


def _state_readiness(state: str, filename: str, readiness: ReadinessResult) -> str:
    if state not in WI_PROCESSABLE_STATES:
        return "complete"
    return "ready" if filename in readiness.ready else "blocked"


class OwnerView:
    """一覧に出すprocessingの項目の所有者。観測（psutil・登録簿）は最初の該当項目で一度だけ作る。  pyfltr: allow-comment"""

    def __init__(self, now: datetime.datetime | None = None) -> None:
        self.now = now or datetime.datetime.now(datetime.UTC)
        self._observer: _lease.Observer | None = None
        self._lane_wis: frozenset[str] | None = None

    def observer(self) -> _lease.Observer:
        if self._observer is None:
            self._observer = _lease.observer()
        return self._observer

    def lane_wis(self) -> frozenset[str]:
        if self._lane_wis is None:
            self._lane_wis = _lane_wis()
        return self._lane_wis

    def describe(self, name: str, metadata: Mapping[str, object]) -> dict[str, object] | None:
        holder = _lease.holder_of(metadata)
        if holder is None:
            return None
        observer = self.observer()
        status = _lease.judge(holder, now=self.now, observer=observer).status
        kind = str(holder.kind) if isinstance(holder, _lease.Owner) else ("delegate" if holder.delegated else "legacy")
        # レーンの所有登録はホストごとにあり、手元の登録で見分けられるのは手元の委譲先だけである。  # pyfltr: allow-comment
        # 別のホストの所有者は記録された種類をそのまま出す。  # pyfltr: allow-comment
        if kind == "delegate" and holder.host == observer.host and name in self.lane_wis():
            kind = "lane"
        return {
            "kind": kind,
            "host": holder.host,
            "status": str(status),
            "session": holder.session,
            "acquired": holder.acquired.isoformat(timespec="seconds"),
            "elapsed_seconds": max(int((self.now - holder.acquired).total_seconds()), 0),
        }


def _lane_wis() -> frozenset[str]:
    """このホストのレーンの所有登録が割り当てたWI。  pyfltr: allow-comment"""
    found: set[str] = set()
    with contextlib.suppress(OSError):
        for path in lane_records.lanes_root().glob("*/*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except OSError, ValueError:
                continue
            wis = record.get("wis") if isinstance(record, dict) else None
            found.update(name for name in wis or () if isinstance(name, str))
    return frozenset(found)


def format_elapsed(seconds: int) -> str:
    hours, _ = divmod(seconds, 3600)
    days, hours = divmod(hours, 24)
    return f"{days}d{hours}h" if days else f"{hours}h" if hours else f"{seconds // 60}m"


def _owner_suffix(view: OwnerView, name: str, metadata: Mapping[str, object]) -> str:
    described = view.describe(name, metadata)
    if described is None:
        return " owner=未記録"
    elapsed = format_elapsed(int(str(described["elapsed_seconds"])))
    return f" owner={described['kind']}@{described['host']} owner_status={described['status']} elapsed={elapsed}"


def _cooldown_basis(metadata: Mapping[str, object]) -> str:
    recheck = metadata.get(WI_COOLDOWN_RECHECK_KEY)
    if recheck is not None:
        return f"cooldown_recheck={recheck}"
    return f"cooldown_reason={metadata.get(WI_COOLDOWN_REASON_KEY) or '未記録'}"


def print_entries(
    selected: list[_wi_entries.EntryRecord],
    readiness: ReadinessResult,
    branch_settings: _wi_branches.Registry | None = None,
) -> None:
    view = OwnerView()
    for header_type in (*WI_TYPES, None):
        group = [entry for entry in selected if entry[4] == header_type]
        if not group:
            continue
        print(f"# {header_type or 'unknown'}")
        for path, target_repo, text, state, entry_type in sorted(group, key=lambda entry: entry[0].name):
            parsed = parse_frontmatter(text)
            # `plan`区分は、廃止した計画ファイル付きの型で保存された終了済み項目を表示で見分けるための読取互換である。
            plan_file = parsed[0].get("plan_file") if parsed is not None else None
            item_kind = "frontmatter-broken" if parsed is None else "plan" if isinstance(plan_file, str) else "normal"
            state_readiness = _state_readiness(state, path.name, readiness)
            label = f"{state}/{item_kind}/{state_readiness}"
            answered = False
            if entry_type == WI_TYPE_UWI and _wi_uwi_scan.is_report(text):
                label = f"{state}/report"
            elif entry_type == WI_TYPE_UWI:
                answered = _wi_uwi_scan.is_uwi_answered(text)
                label = (
                    f"{state}/answered/blocked"
                    if answered and state_readiness == "blocked"
                    else f"{state}/answered"
                    if answered
                    else f"{state}/unanswered"
                )

            if sys.stdout.isatty():
                repo_budget = target_repo_budget(path.name, label)
                display_repo = truncate_target_repo(target_repo, max_width=repo_budget)
            else:
                display_repo = target_repo
            reason = (
                readiness.blocked_reasons.get(path.name)
                if state_readiness == "blocked" and (entry_type != WI_TYPE_UWI or answered)
                else None
            )
            reason_suffix = (
                f" blocked_reason={_DISPLAY_REASONS.get(reason, reason)}"
                if reason is not None and reason != "frontmatter-broken"
                else ""
            )
            branch = _wi_branches.effective(text, target_repo, branch_settings or {})
            if branch is not None:
                reason_suffix = f" target_branch={branch}{reason_suffix}"
            if reason == "cooldown-until":
                cooldown_until = dict(readiness.cooldown_values)[path.name]
                reason_suffix += f" cooldown_until={cooldown_until} {_cooldown_basis(parsed[0] if parsed is not None else {})}"
            if state == WI_STATE_PROCESSING and parsed is not None:
                reason_suffix += _owner_suffix(view, path.name, parsed[0])
            prefix = f"{path.name}: {display_repo} [{label}]{reason_suffix} "
            available_width = shutil.get_terminal_size().columns - display_width(prefix) if sys.stdout.isatty() else sys.maxsize
            summary = (
                uwi_body_summary(text, available_width) if entry_type == WI_TYPE_UWI else body_summary(text, available_width)
            )
            print(f"{prefix}{summary}")


def _staleness(
    text: str, local_worktree: pathlib.Path | None, now: datetime.datetime, *, base: str = "HEAD"
) -> dict[str, object]:
    """target_commit以後に12時間以上経過したcommitがあるかを返す。

    `base`は比較先のrevisionで、系統を持つ項目ではその系統のリモートブランチを渡す。

    履歴は項目の`target_repo`に対応するローカル作業ツリーで調べる。
    frontmatterの`target_repo`は正規化リモートURLであり`git -C`へ渡せないため、引数を作業ツリーのパスに限る。
    対応する作業ツリーが無い場合は`git`を起動せず`local-worktree-unavailable`を返し、
    作業ツリーで`git rev-list`が失敗した場合（`target_commit`が履歴に無い場合など）の`history-unavailable`と区別する。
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


def _json_text(value: object) -> str | None:
    """保存値を文字列のまま返す。YAMLが日時へ解釈した値はISO 8601へ戻す。  pyfltr: allow-comment"""
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime.datetime) else str(value)


def _print_json_entries(
    selected: list[_wi_entries.EntryRecord],
    readiness: ReadinessResult,
    *,
    include_staleness: bool = False,
    staleness_now: datetime.datetime | None = None,
    local_worktrees: Mapping[str, pathlib.Path] | None = None,
    branch_settings: _wi_branches.Registry | None = None,
) -> None:
    now = staleness_now or datetime.datetime.now(datetime.UTC)
    view = OwnerView()
    for path, target_repo, text, state, entry_type in sorted(selected, key=lambda entry: entry[0].name):
        state_readiness = _state_readiness(state, path.name, readiness)
        answered = entry_type == WI_TYPE_UWI and _wi_uwi_scan.is_uwi_answered(text)
        reason = (
            readiness.blocked_reasons.get(path.name)
            if state_readiness == "blocked" and (entry_type != WI_TYPE_UWI or answered)
            else None
        )
        summary = uwi_body_summary(text, sys.maxsize) if entry_type == WI_TYPE_UWI else body_summary(text, sys.maxsize)
        metadata, body = parse_frontmatter(text) or ({}, "")
        branch = _wi_branches.effective(text, target_repo, branch_settings or {})
        record: dict[str, object] = {
            "filename": path.name,
            "type": entry_type,
            "target_repo": target_repo,
            **({} if branch is None else {"target_branch": branch}),
            "state": state,
            "ready": state in WI_PROCESSABLE_STATES and path.name in readiness.ready,
            "blocked_reason": reason,
            "source": parse_source(text),
            "has_merge_branch": entry_type == WI_TYPE_AWI and has_merge_branch(metadata),
            "merge_branch": _wi_filters.merge_branch(entry_type, metadata),
            "cooldown_until": _json_text(metadata.get("cooldown_until")),
            "cooldown_reason": _json_text(metadata.get(WI_COOLDOWN_REASON_KEY)),
            "cooldown_recheck": _waits.recheck_count(dict(metadata)) if WI_COOLDOWN_RECHECK_KEY in metadata else None,
            "owner": view.describe(path.name, metadata) if state == WI_STATE_PROCESSING else None,
            "summary": summary,
        }
        if include_staleness:
            record["staleness"] = _staleness(
                text,
                (local_worktrees or {}).get(target_repo),
                now,
                base="HEAD" if branch is None else f"refs/remotes/origin/{branch}",
            )
        print(json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def _print_summary_entries(selected: list[_wi_entries.EntryRecord]) -> None:
    for path, _, text, _, entry_type in sorted(selected, key=lambda entry: entry[0].name):
        summary = uwi_body_summary(text, sys.maxsize) if entry_type == WI_TYPE_UWI else body_summary(text, sys.maxsize)
        record = {"filename": path.name, "summary": summary}
        print(json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def _local_worktrees(args: argparse.Namespace, target_values: list[str]) -> dict[str, pathlib.Path]:
    worktrees: dict[str, pathlib.Path] = {}
    if getattr(args, "target_repo_defaulted", False):
        for value in target_values:
            worktrees.setdefault(value, resolve_local_worktree(None))
        return worktrees
    for value in target_values:
        if pathlib.Path(value).expanduser().exists():
            worktrees.setdefault(resolve_repo_id(value), resolve_local_worktree(value))
    return worktrees


def _staleness_paths(private_notes: pathlib.Path, filenames: list[str]) -> list[pathlib.Path]:
    paths = []
    for name in dict.fromkeys(filenames):
        if DATED_NAME.fullmatch(name) is None:
            raise ActionableError(
                f"鮮度照会のWIファイル名が不正: {name}",
                next_action="YYYYMMDD-HHMMSS-NNN.md形式のファイル名を指定して再実行する",
            )
        dated = _wi_entries.entry_path(private_notes, name)
        candidates = (dated, *(private_notes / state / name for state in WI_STATES))
        path = next((candidate for candidate in candidates if candidate.is_file()), None)
        if path is None:
            raise ActionableError(
                f"指定されたWIが見つからない: {name}",
                next_action="ファイル名と同期状態を確かめ、対象のWI名を指定して再実行してください",
            )
        if not path.resolve().is_relative_to(private_notes.resolve()):
            raise ActionableError(
                f"指定されたWIが管理領域の外を指す: {name}",
                next_action="対象のWIを正規の保存先へ戻して再実行してください",
            )
        paths.append(path)
    return paths


def _validate_named_staleness_options(args: argparse.Namespace) -> None:
    """指定名照会で使わない一覧条件を同期前に拒む。"""
    if (
        any(
            getattr(args, option, None)
            for option in (
                "configured_repos",
                "snapshot_output",
                "new_since",
                "count",
                "summary_only",
                "jsonl",
                "no_jsonl",
                "with_staleness",
                "target_branch",
                "source",
            )
        )
        or args.type != ["all"]
        or args.answered != ["all"]
        or getattr(args, "user_comment", "all") != "all"
        or getattr(args, "merge_branch", "all") != "all"
    ):
        args.subparser.error("--staleness-forでは--state・--target-repo・同期以外の一覧条件と出力は省略値にしてください。")


def _print_named_staleness(args: argparse.Namespace, private_notes: pathlib.Path, filenames: list[str]) -> None:
    targets = args.target_repo or []
    matcher = _wi_filters.TargetRepoMatcher([resolve_repo_id(target) for target in targets] or None)
    worktrees = _local_worktrees(args, targets)
    branches = _wi_branches.registry()
    states = _wi_filters.resolve_states(args.status)
    now = datetime.datetime.now(datetime.UTC)
    entries = []
    texts = EntryTexts()
    for path in _staleness_paths(private_notes, filenames):
        try:
            text = texts.read(path)
        except OSError as error:
            raise ActionableError(
                f"指定されたWIを読めない: {path.name} ({error})",
                next_action="対象の保存先と読取権限を確かめて再実行する",
            ) from error
        repo = parse_target_repo(text)
        if not matcher.matches(repo):
            raise ActionableError(
                f"指定されたWIの対象リポジトリが一致しない: {path.name}",
                next_action="WI名と対象作業ツリーを確かめて再実行する",
            )
        state = "inbox" if parse_frontmatter(text) is None else _wi_entries.entry_state_of(path, text)
        if state not in states:
            continue
        branch = _wi_branches.effective(text, repo, branches)
        entries.append((path.name, text, worktrees.get(repo), "HEAD" if branch is None else f"refs/remotes/origin/{branch}"))
    for name, text, worktree, base in entries:
        print(json.dumps({"filename": name, "staleness": _staleness(text, worktree, now, base=base)}, ensure_ascii=False))


def _print_candidates(snapshot: RepositorySnapshot) -> None:
    for record in snapshot.candidate_records():
        record.pop("body")
        print(json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def cmd_list(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    filenames = getattr(args, "staleness_for", None)
    candidate_only = getattr(args, "selection_candidates", False)
    if candidate_only and (
        filenames
        or args.count
        or args.summary_only
        or getattr(args, "no_jsonl", False)
        or getattr(args, "new_since", None) is not None
        or args.source
        or set(args.status) != {"processable"}
        or set(args.type) != {"all"}
        or set(args.answered) != {"all"}
        or getattr(args, "user_comment", "all") != "all"
        or getattr(args, "merge_branch", "all") != "all"
    ):
        args.subparser.error(
            "--selection-candidatesは--state=processableと対象リポジトリ・系統を指定し、他の条件と併用できない"
        )
    if filenames:
        _validate_named_staleness_options(args)
    baseline = _wi_snapshot.read(args.new_since) if getattr(args, "new_since", None) is not None else None
    background_sync.prepare_read(private_notes, skip=args.skip_pull, force=getattr(args, "pull", False))
    if not args.skip_pull and (
        (reconciled := _lease.reconcile(private_notes, now=datetime.datetime.now(datetime.UTC), observer=_lease.observer()))
        and (guidance := _lease.unleased_guidance(reconciled.unleased))
    ):
        _outcome.report_warning(guidance[0], next_action=guidance[1])
    if filenames:
        _print_named_staleness(args, private_notes, filenames)
        return
    texts = EntryTexts()
    undecodable: list[pathlib.Path] = []
    all_entries = tuple(
        _wi_entries.iter_entries(private_notes, WI_STATES, None, texts=texts, indexed=True, on_undecodable=undecodable.append)
    )
    _wi_entries.warn_undecodable(undecodable)
    configured = getattr(args, "configured_repos", False)
    repositories = _config.resolve_configured_repositories() if configured else None

    def configured_start() -> tuple[list[tuple[str, str | None]], frozenset[_wi_snapshot.Identifier]]:
        if not configured:
            values = args.target_repo if isinstance(args.target_repo, list) else [args.target_repo] if args.target_repo else []
            repos = tuple(dict.fromkeys(resolve_repo_id(repo) for repo in values))
            branch = _wi_branches.requested_filter(args, repos, _wi_branches.registry())
            return [(repo, branch) for repo in repos], frozenset()
        selected = _config.resolve_configured_repositories() if repositories is None else repositories
        branches = _wi_branches.registry() if any(repo.branch is not None for repo in selected) else {}
        return (
            [(repo.repo_id, repo.branch) for repo in selected],
            _wi_snapshot.identifiers(
                entry
                for index, repo in enumerate(selected)
                for entry in _configured_entries(all_entries, repo, branches, include_broken=index == 0)
            ),
        )

    output = getattr(args, "snapshot_output", None)
    snapshots = configured_repo_snapshot(private_notes, repositories, entries=all_entries) if configured else ()
    candidate_list = baseline is None and "processable" in args.status
    recorded = _wi_snapshot.record_list_start(
        private_notes,
        all_entries,
        configured_start=configured_start,
        candidate_list=candidate_list,
        output=output,
        configured_output=configured,
        ready_by_target=(
            {json.dumps([row.repository.repo_id, row.repository.branch]): sorted(row.readiness.ready) for row in snapshots}
            if configured and candidate_list
            else None
        ),
    )
    if configured:
        configured_branches = _wi_branches.registry()
        if output is not None and not recorded:
            _wi_snapshot.save(output, (entry for item in snapshots for entry in item.entries))
        if candidate_only:
            for snapshot in snapshots:
                _print_candidates(snapshot)
            return
        total = 0
        for snapshot in snapshots:
            states = _wi_filters.resolve_states(args.status)
            kinds = {args.type} if isinstance(args.type, str) else set(args.type)
            selected = [
                entry
                for entry in (
                    _wi_snapshot.new_entries(snapshot.entries, baseline) if baseline is not None else snapshot.entries
                )
                if entry[3] in states
                and ("all" in kinds or entry[4] in kinds)
                and _wi_filters.answered_matches(entry[4], entry[2], args.answered)
                and _wi_filters.source_matches_any(parse_source(entry[2]), args.source)
                and _wi_filters.user_comment_matches(entry[2], getattr(args, "user_comment", "all"))
                and (
                    getattr(args, "merge_branch", "all") == "all"
                    or _wi_filters.merge_branch_matches(_wi_filters.merge_branch_of_text(entry[4], entry[2]), args.merge_branch)
                )
            ]
            total += len(selected)
            if args.count:
                continue
            if args.summary_only:
                _print_summary_entries(selected)
            elif getattr(args, "jsonl", False) or (is_agent_environment() and not getattr(args, "no_jsonl", False)):
                _print_json_entries(
                    selected,
                    snapshot.readiness,
                    include_staleness=getattr(args, "with_staleness", False),
                    local_worktrees={snapshot.repository.repo_id: snapshot.repository.worktree},
                    branch_settings=configured_branches,
                )
            else:
                print_entries(selected, snapshot.readiness, configured_branches)
        if args.count:
            print(total)
        return
    target_values = args.target_repo if isinstance(args.target_repo, list) else [args.target_repo] if args.target_repo else []
    resolved_repos = tuple(dict.fromkeys(resolve_repo_id(repo) for repo in target_values))
    readiness_target = resolved_repos[0] if len(resolved_repos) == 1 else None
    branch_settings = _wi_branches.registry()
    target_branch = _wi_branches.requested_filter(args, resolved_repos, branch_settings)
    if output is not None and not recorded:
        _wi_snapshot.save(output, all_entries)
    readiness = _wi_readiness.calculate_readiness(
        private_notes,
        readiness_target,
        texts=texts,
        snapshot=all_entries,
        branch_settings=branch_settings,
        target_branch=target_branch if readiness_target is not None else None,
    )

    selected = _wi_entries.select_entries(
        private_notes,
        status=args.status,
        target_repo=resolved_repos or None,
        entry_type=args.type,
        answered=args.answered,
        source=args.source,
        texts=texts,
        snapshot=_wi_snapshot.new_entries(all_entries, baseline) if baseline is not None else all_entries,
        target_branch=target_branch,
        branch_settings=branch_settings,
        user_comment=getattr(args, "user_comment", "all"),
        merge_branch=getattr(args, "merge_branch", "all"),
    )

    if candidate_only:
        if readiness_target is None:
            args.subparser.error("--selection-candidatesは対象リポジトリを1つ指定するか、--configured-reposを使う")
            return
        local = resolve_local_worktree(target_values[0] if target_values else None)
        repository = _config.ConfiguredRepository(readiness_target, local, local / ".git", target_branch)
        _print_candidates(RepositorySnapshot(repository, tuple(selected), readiness, private_notes))
        return

    if args.count:
        print(len(selected))
        return

    if args.summary_only:
        _print_summary_entries(selected)
        return

    if getattr(args, "jsonl", False) or (is_agent_environment() and not getattr(args, "no_jsonl", False)):
        include_staleness = getattr(args, "with_staleness", False)
        _print_json_entries(
            selected,
            readiness,
            include_staleness=include_staleness,
            local_worktrees=_local_worktrees(args, target_values) if include_staleness else None,
            branch_settings=branch_settings,
        )
        return

    print_entries(selected, readiness, branch_settings)


def progress_new_wis(
    session_id: str, *, targets: frozenset[tuple[str, str | None]] | None = None, track_merges: bool = False
) -> tuple[NewWorkItem, ...] | None:
    result = progress_wi_snapshot(session_id, targets=targets, track_merges=track_merges)
    return None if result is None else result.new_wis


@dataclasses.dataclass(frozen=True)
class ProgressWiSnapshot:
    new_wis: tuple[NewWorkItem, ...] | None
    repositories: tuple[RepositorySnapshot, ...]
    registered: tuple[_config.ConfiguredRepository, ...]
    baseline_error: str | None = None
    initial_readiness: dict[str, tuple[float, frozenset[str]]] = dataclasses.field(default_factory=dict)
    revision: str | None = None
    unconfirmed: dict[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)

    @property
    def freshness(self) -> str:
        if self.revision is None:
            return "WIのコミット済み記録を取得できないため、鮮度は未確認。"
        return f"WIの基点: ローカルのコミット {self.revision}。同期先の先端と一致するかは未確認。"


def _sync_progress_notes(private_notes: pathlib.Path) -> None:
    _wi_sync.ensure_mutation_allowed(private_notes)
    # 点検は操作を止めないよう待機を制限し、分岐時のrebaseと旧形式移行は通常の一覧へ任せる。  # pyfltr: allow-comment
    with _git_command.timeout_scope(8.0):
        if has_remote(private_notes):
            _wi_sync.run_git(["fetch"], private_notes, forward_error_output=False)
            _wi_sync.run_git(["merge", "--ff-only", "@{u}"], private_notes, forward_error_output=False)
        elif _git_command.run(["remote"], cwd=private_notes, capture_output=True, check=True).stdout.strip():
            raise ValueError("private-notesの同期先が設定されていない")


def _current_progress(
    private_notes: pathlib.Path,
    registered: tuple[_config.ConfiguredRepository, ...],
    *,
    branch_settings: _wi_branches.Registry | None,
    sync: bool,
) -> ProgressWiSnapshot:
    if not private_notes.is_dir():
        raise ValueError("private-notesを読めない")
    # 開始時集合が欠けても、現在の候補で作り直さない。  # pyfltr: allow-comment
    with _wi_sync.repo_lock(private_notes, timeout=0) if sync else contextlib.nullcontext():
        if sync:
            _sync_progress_notes(private_notes)
        snapshots = configured_repo_snapshot(private_notes, registered, branch_settings=branch_settings, partial_results=True)
        return ProgressWiSnapshot(None, snapshots, registered)


def status_snapshot(private_notes: pathlib.Path, target: str | None, *, pull: bool) -> ProgressWiSnapshot:
    settings = _config_settings.repository_settings(read_only=True)
    repositories = _config.resolve_configured_repositories(settings=settings)
    registries = _config.repository_branch_settings(settings=settings)
    registered = tuple(repo for repo in repositories if target is None or repo.repo_id == target)
    return _current_progress(private_notes, registered, branch_settings=registries, sync=pull)


def recorded_observation_wis(snapshot: RepositorySnapshot, *, selected: frozenset[str] = frozenset()) -> tuple[str, ...]:
    names = []
    for path, _repo, text, state, kind in snapshot.entries:
        if state != WI_STATE_PROCESSING or kind != WI_TYPE_AWI:
            continue
        lines = _wi_observation.latest_lines(text)
        mode = next((line.rstrip() for line in lines or () if line.strip()), "")
        if mode == OBSERVATION_ONLY_RESUME_LINE or (lines is None and path.name in selected):
            names.append(path.name)
    return tuple(sorted(names))


_PROGRESS_CATEGORIES = ("pending_merge", "new_wi", "tracked_merge")


def _read_progress_scopes(
    notes: pathlib.Path,
    repositories: tuple[_config.ConfiguredRepository, ...],
    branches: _wi_branches.Registry | None,
) -> tuple[str | None, tuple[RepositorySnapshot, ...], str | None]:
    try:
        revision, entries = _progress_source.committed_entries(notes)
    except (OSError, ValueError, ActionableError, subprocess.SubprocessError) as error:
        reason = f"WIのコミット済み記録を読めない（{type(error).__name__}）"
        return None, tuple(RepositorySnapshot(repo, (), ReadinessResult(), notes, reason) for repo in repositories), reason
    scopes = configured_repo_snapshot(notes, repositories, entries=entries, branch_settings=branches, partial_results=True)
    return revision, tuple(dataclasses.replace(scope, revision=revision) for scope in scopes), None


def _read_progress_baseline(row: dict) -> frozenset[_wi_snapshot.Identifier]:
    return _wi_snapshot.read(pathlib.Path(row["path"]), expected_digest=row["digest"]) - {
        tuple(identifier) for identifier in row.get("unanswered", ())
    }


def _progress_rows(
    scope: RepositorySnapshot,
    baseline: frozenset[_wi_snapshot.Identifier] | None,
    session_id: str,
    track_merges: bool,  # noqa: FBT001
    uncertain: dict[str, list[str]],
) -> dict[str, NewWorkItem]:
    rows = {}
    ready = set(scope.readiness.ready)
    waiting = set(scope.readiness.internal_dependency_waits)
    candidates = [
        entry
        for entry in scope.entries
        if entry[3] in WI_PROCESSABLE_STATES
        and (entry[3] == WI_STATE_PROCESSING or entry[0].name in ready or entry[0].name in waiting)
        and not (entry[4] == WI_TYPE_UWI and not _wi_uwi_scan.is_uwi_answered(entry[2]))
    ]
    new = {entry[0] for entry in _wi_snapshot.new_entries(candidates, baseline)} if baseline is not None else set()
    started = _lease.held(session_id, scope.private_notes) if new else {}
    with _git_command.timeout_scope(3.0):
        for path, _repo, body, state, kind in candidates:
            source = parse_source(body) or "未指定"
            if source != "未指定" and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", source):
                source = "その他"
            has_branch = kind == WI_TYPE_AWI and has_merge_branch((parse_frontmatter(body) or ({}, ""))[0])
            merge = track_merges and has_branch and path.name in ready
            if state == WI_STATE_PROCESSING:
                if path not in new:
                    continue
                lease_id = started.get(path.name)
                if not lease_id or _lease.lease_id(body) != lease_id:
                    category = "pending_merge" if has_branch else "new_wi"
                    why = f"{scope.repository.key} / {path.name}: 着手記録を照合できない（コミット済みWIとの比較）"
                    uncertain[category].append(why)
                    if merge:
                        uncertain["tracked_merge"].append(why)
                    continue
                if not merge:
                    continue
            elif path not in new and not merge:
                continue
            rows[path.name] = NewWorkItem(
                path.name,
                source,
                has_branch,
                state if merge else None,
                answered_inbox=kind == WI_TYPE_UWI and state == WI_STATE_INBOX,
            )
    return rows


def progress_wi_snapshot(
    session_id: str,
    *,
    targets: frozenset[tuple[str, str | None]] | None = None,
    track_merges: bool = False,
    include_current: bool = False,
    registered: tuple[_config.ConfiguredRepository, ...] | None = None,
    branch_settings: _wi_branches.Registry | None = None,
) -> ProgressWiSnapshot | None:
    try:
        saved = _wi_snapshot.progress_sources(session_id)
    except OSError, ValueError, KeyError, TypeError:
        saved = {}
        start_error = "開始時集合の登録を読めない"
    else:
        start_error = None
    usable = {
        key: row
        for key, row in saved.items()
        if isinstance(row, dict)
        and all(isinstance(row.get(field), str) and row[field] for field in ("repo", "notes", "path", "digest"))
        and (row.get("branch") is None or isinstance(row["branch"], str))
        and "branch" in row
    }
    if len(usable) != len(saved):
        start_error = "開始時集合の登録が不正"
    saved = usable
    if not saved and not include_current:
        return None
    if registered is None or branch_settings is None:
        settings = _config_settings.repository_settings(read_only=True)
        if registered is None:
            registered = _config.resolve_configured_repositories(settings=settings)
        if branch_settings is None:
            branch_settings = _config.repository_branch_settings(settings=settings)
    by_key = {(repo.repo_id, repo.branch): repo for repo in registered}
    saved_scopes = {(row["repo"], row["branch"]): row for row in saved.values()}
    compared = {}
    selected = []
    for key, repo in by_key.items():
        row = saved_scopes.get(key) or saved_scopes.get((key[0], None))
        if targets is not None and not any(
            target == key[0]
            and (branch in (None, key[1]) or (row and row["branch"] is None and (target, branch) not in by_key))
            for target, branch in targets
        ):
            continue
        selected.append(repo)
        if row:
            compared[key] = row

    notes = {row["notes"] for row in compared.values()}
    private_notes = pathlib.Path(next(iter(notes))) if len(notes) == 1 else _private_notes.default_private_notes()
    if not include_current and not compared:
        return None
    repositories = tuple(selected) if include_current else tuple(by_key[key] for key in compared)
    revision, scopes, source_error = _read_progress_scopes(private_notes, repositories, branch_settings)
    rows: dict[str, NewWorkItem] = {}
    unknown: dict[str, list[str]] = {category: [] for category in _PROGRESS_CATEGORIES}
    unmatched = {
        repo if branch is None else f"{repo}@{branch}"
        for (repo, branch) in saved_scopes
        if not any(key[0] == repo and (branch is None or key[1] == branch) for key in compared)
        and (targets is None or any(target == repo and requested in (None, branch) for target, requested in targets))
    }
    baseline_error = source_error or start_error
    if start_error:
        for category in _PROGRESS_CATEGORIES:
            unknown[category].append(start_error)
    if unmatched:
        removed = "、".join(sorted(unmatched))
        current = "、".join(repo.key for repo in selected) or "なし"
        baseline_error = (
            f"開始時の対象（{removed}）に対応する現在の登録がない（現在: {current}）。"
            "`atk config repos list`で登録を確認するか、開始時集合を手動照合してください"
        )
        for category in _PROGRESS_CATEGORIES:
            unknown[category].append(baseline_error)
    complete_baselines: set[tuple[str, str | None]] = set()
    for scope in scopes:
        repo = scope.repository
        row = compared.get((repo.repo_id, repo.branch))
        reason = scope.problem
        if reason is None:
            if row is None:
                reason = start_error or ("開始時集合なし" if not saved else "開始時集合と対象が一致しない")
            elif row["notes"] != str(private_notes):
                reason = "開始時の保存先が一致しない"
            else:
                try:
                    baseline = _read_progress_baseline(row)
                except ActionableError, TypeError, ValueError:
                    reason = "開始時集合を読めない"
                else:
                    complete_baselines.add((repo.repo_id, repo.branch))
                    rows.update(_progress_rows(scope, baseline, session_id, track_merges, unknown))
            if reason and track_merges:
                rows.update(_progress_rows(scope, None, session_id, track_merges, unknown))
        if reason:
            baseline_error = baseline_error or reason
            for category in _PROGRESS_CATEGORIES:
                unknown[category].append(f"{repo.key}: {reason}")
    if not scopes and not start_error and (source_error or not saved):
        for category in _PROGRESS_CATEGORIES:
            unknown[category].append(baseline_error or "開始時集合なし")

    initial_readiness = {
        by_key[key].key: (stamp, frozenset(names))
        for key, source in compared.items()
        if key in complete_baselines
        and isinstance(stamp := source.get("ready_checked_at"), float)
        and key[1] == source.get("branch")
        and isinstance(names := source.get("ready"), list)
        and all(isinstance(name, str) for name in names)
    }
    return ProgressWiSnapshot(
        tuple(rows[name] for name in sorted(rows)) if complete_baselines or rows else None,
        scopes,
        tuple(selected),
        baseline_error=baseline_error,
        initial_readiness=initial_readiness,
        revision=revision,
        unconfirmed={category: tuple(reasons) for category, reasons in unknown.items() if reasons},
    )
