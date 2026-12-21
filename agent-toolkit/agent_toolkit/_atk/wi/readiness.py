import dataclasses
import datetime
import functools
import pathlib
from collections import Counter
from collections.abc import Iterable
from typing import Literal

from agent_toolkit._atk.serve.entry_index import IndexedEntry
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import deferred_merge, observation_record
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filters as _wi_filters
from agent_toolkit._atk.wi.constants import (
    OBSERVATION_ONLY_RESUME_LINE,
    WI_ACTIVE_STATES,
    WI_PROCESSABLE_STATES,
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_REJECTED,
    WI_STATES,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
    WI_WHEN_IDLE_KEY,
    is_when_idle,
)
from agent_toolkit._atk.wi.entry_text import EntryText, EntryTexts, parse_frontmatter
from agent_toolkit._atk.wi.uwi_scan import has_pending_user_post as _has_pending_user_post
from agent_toolkit._atk.wi.uwi_scan import is_report as _is_uwi_report
from agent_toolkit._atk.wi.uwi_scan import is_uwi_answered as _is_uwi_answered
from agent_toolkit._common import wi_archive
from agent_toolkit._git import remote as _git_remote

type RepairKind = Literal["frontmatter"]


@dataclasses.dataclass(frozen=True)
class QueueEntry:
    filename: str
    text: str
    kind: str | None
    target_repo: str | None
    uwi_answered: bool | None
    frontmatter_broken: bool
    cooldown_present: bool
    cooldown_until: object | None
    legacy_dependency: dict[str, object] | None
    repair_target_filename: str | None
    repair_kind: RepairKind | None


@dataclasses.dataclass(frozen=True)
class ReadinessResult:
    ready: tuple[str, ...] = ()
    blocked: tuple[str, ...] = ()
    internal_dependency_waits: tuple[str, ...] = ()
    frontmatter_broken: tuple[str, ...] = ()
    frontmatter_broken_needs_uwi: tuple[str, ...] = ()
    invalid_dependencies: tuple[str, ...] = ()
    missing_dependencies: tuple[str, ...] = ()
    self_dependencies: tuple[str, ...] = ()
    cyclic_dependencies: tuple[str, ...] = ()
    cooldown_pending: tuple[str, ...] = ()
    when_idle_pending: tuple[str, ...] = ()
    invalid_cooldowns: tuple[str, ...] = ()
    cooldown_values: tuple[tuple[str, str], ...] = ()
    unregistered_branches: tuple[str, ...] = ()
    unconfirmed_branches: frozenset[str] = frozenset()
    unconfirmed_dependency_waits: tuple[tuple[str, str], ...] = ()
    unanswered_uwi_waits: frozenset[str] = frozenset()
    internal_prerequisites: tuple[tuple[str, tuple[str, ...]], ...] = ()
    startable_together: frozenset[str] = frozenset()
    """内部の先行を待つWIのうち、自分も先行の全ても`inbox`で、1組で割り当てれば始められるもの。  pyfltr: allow-comment"""

    @functools.cached_property
    def blocked_reasons(self) -> dict[str, str]:
        """CLI既定の理由の優先順を維持する。後の更新が優先。  pyfltr: allow-comment"""
        internal = set(self.internal_dependency_waits)
        reasons = {
            filename: "dependency-unmet-internal" if filename in internal else "dependency-unmet-external"
            for filename in self.blocked
            if filename not in self.unconfirmed_branches
        }
        reasons.update(self.unconfirmed_dependency_waits)
        for reason, filenames in (
            ("when-idle", self.when_idle_pending),
            ("cooldown-until", self.cooldown_pending),
            ("cyclic-dependency", self.cyclic_dependencies),
            ("self-dependency", self.self_dependencies),
            ("missing-dependency", self.missing_dependencies),
            ("invalid-dependency", self.invalid_dependencies),
            ("invalid-cooldown", self.invalid_cooldowns),
            ("branch-unregistered", self.unregistered_branches),
            ("frontmatter-broken", self.frontmatter_broken),
        ):
            reasons.update(dict.fromkeys(filenames, reason))
        return reasons

    @property
    def actionable_count(self) -> int:
        repair_targets = {
            *self.frontmatter_broken_needs_uwi,
            *self.invalid_dependencies,
            *self.missing_dependencies,
            *self.self_dependencies,
            *self.cyclic_dependencies,
            *self.invalid_cooldowns,
        }
        return len(set(self.ready) | repair_targets)


def _normalized_repo_or_none(
    value: str | None,
    resolver_cache: dict[str, str | None] | None = None,
) -> str | None:
    """対象リポジトリを正規化する。解析できない値はNoneを返す。

    frontmatterが破損したエントリや対象リポジトリ未設定のエントリが1件でもあると
    キュー全体の読み込みが失敗するため、そのエントリだけを依存判定の対象外にする。
    """
    if not value:
        return None
    if resolver_cache is None:
        resolver_cache = {}
    if value not in resolver_cache:
        resolver_cache[value] = _git_remote.resolve_repo_identifier(value)
    return resolver_cache[value]


def count_pending_entries(
    private_notes: pathlib.Path,
    target_repo: str | None = None,
) -> int:
    return calculate_readiness(private_notes, target_repo).actionable_count


def _queue_entry(
    path: pathlib.Path,
    entry_repo: str,
    text: str,
    entry_type: str | None,
) -> QueueEntry:
    text = text if isinstance(text, EntryText) else EntryText(text)
    parsed = parse_frontmatter(text)
    frontmatter_broken = parsed is None
    data = parsed[0] if parsed is not None else {}
    repair_target = data.get("repair_target") if entry_type == WI_TYPE_UWI else None
    raw_repair_kind = data.get("repair_kind") if entry_type == WI_TYPE_UWI else None
    repair_kind: RepairKind | None
    if not isinstance(repair_target, str):
        repair_kind = None
    elif raw_repair_kind is None or raw_repair_kind == "frontmatter":
        repair_kind = "frontmatter"
    else:
        repair_kind = None
    schedule = data.get("queue_schedule")
    legacy_dependency = schedule.get("dependency") if isinstance(schedule, dict) else None
    cooldown = data.get("cooldown_until")
    if entry_type == WI_TYPE_AWI and data.get("state") == WI_STATE_INBOX and OBSERVATION_ONLY_RESUME_LINE in text:
        wait = _observation_until(text)
        saved = applicable_cooldown_until(entry_type, cooldown)
        if wait and ("cooldown_until" not in data or (saved and saved < wait)):
            cooldown = wait.isoformat()
    return QueueEntry(
        filename=path.name,
        text=text,
        kind=entry_type,
        target_repo=entry_repo,
        uwi_answered=_is_uwi_answered(text) if entry_type == WI_TYPE_UWI else None,
        frontmatter_broken=frontmatter_broken,
        cooldown_present="cooldown_until" in data or cooldown is not None,
        cooldown_until=cooldown,
        legacy_dependency=legacy_dependency if isinstance(legacy_dependency, dict) else None,
        repair_target_filename=repair_target if isinstance(repair_target, str) else None,
        repair_kind=repair_kind,
    )


def _observation_until(text: str) -> datetime.datetime | None:
    """反映や再実装の追記で待ちを解けるよう、観測待ちをWIの冷却期限には書き込まない。  pyfltr: allow-comment"""
    if not deferred_merge.observation_only(text):
        return None
    fields = dict(
        line[2:].split(": ", 1)
        for line in observation_record.latest_lines(text) or []
        if line.startswith("- ") and ": " in line
    )
    earliest = fields.get("観測できる最も早い時刻")
    if earliest == "不明" and not fields.get(observation_record.REFLECTION_FIELD):
        earliest = fields.get("確認期限")
    return applicable_cooldown_until(WI_TYPE_AWI, earliest)


def _effective_dependencies(
    entry: QueueEntry,
    resolver_cache: dict[str, str | None],
) -> tuple[str, ...] | None:
    parsed = parse_frontmatter(entry.text)
    return _dependency_names(parsed[0] if parsed is not None else {}, entry.legacy_dependency, resolver_cache)


def _dependency_names(
    data: dict[str, object],
    legacy: dict[str, object] | None,
    resolver_cache: dict[str, str | None],
) -> tuple[str, ...] | None:
    if "depends_on" in data:
        raw = data["depends_on"]
        if not isinstance(raw, list) or any(not isinstance(value, str) for value in raw):
            return None
        return tuple(dict.fromkeys(value for value in raw if isinstance(value, str)))
    if legacy is None or legacy.get("kind") in (None, "none"):
        return ()
    kind = legacy.get("kind")
    if kind in ("entries", "external-repo-entry"):
        filenames = legacy.get("filenames")
        if (
            not isinstance(filenames, list)
            or not filenames
            or any(not isinstance(value, str) or not value for value in filenames)
        ):
            return None
        if kind == "external-repo-entry":
            target_repo = legacy.get("target_repo")
            if not isinstance(target_repo, str) or _normalized_repo_or_none(target_repo, resolver_cache) is None:
                return None
        return tuple(dict.fromkeys(value for value in filenames if isinstance(value, str)))
    if kind == "external-user":
        filename = legacy.get("uwi_filename")
        condition = legacy.get("condition")
        return (filename,) if isinstance(filename, str) and filename and isinstance(condition, str) and condition else None
    if kind == "external-upstream":
        recheck_after = legacy.get("recheck_after")
        condition = legacy.get("condition")
        hold_reason = legacy.get("hold_reason")
        if (
            not all(isinstance(value, str) and value for value in (recheck_after, condition, hold_reason))
            or _parse_legacy_recheck_after(recheck_after) is None
        ):
            return None
        return ()
    if kind == "inbox-empty":
        return ()
    return None


def _has_explicit_dependencies(entry: QueueEntry) -> bool:
    parsed = parse_frontmatter(entry.text)
    return parsed is not None and "depends_on" in parsed[0]


def _parse_legacy_recheck_after(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def applicable_cooldown_until(kind: str | None, value: object) -> datetime.datetime | None:
    """保存された再処理抑制期限のうち、冷却期限として適用できる日時を返す。

    期限を適用するのはAWIだけとする。UWIはユーザーの判断を待つ項目であり、時間経過で解消する待機へ変えない。
    AWI以外の種別、空・解析不能・タイムゾーンなしの値では`None`を返す。
    着手可否判定と`atk serve`の画面用の期限はこの判定を共有し、日時の解析だけを再利用して種別の条件を省かない。
    """
    if kind != WI_TYPE_AWI or not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _can_become_candidate(entry: QueueEntry) -> bool:
    if entry.kind != WI_TYPE_UWI:
        return True
    return entry.uwi_answered is True


def _internal_dependency_waits(
    wait_targets: dict[tuple[str, str | None], tuple[QueueEntry, ...]],
    ready: set[tuple[str, str | None]],
) -> set[tuple[str, str | None]]:
    internal = set(wait_targets)

    def is_candidate(target: QueueEntry) -> bool:
        if not _can_become_candidate(target):
            return False
        key = (target.filename, target.target_repo)
        return key in ready or key in internal

    changed = True
    while changed:
        changed = False
        for key in tuple(internal):
            if not all(is_candidate(target) for target in wait_targets[key]):
                internal.discard(key)
                changed = True
    return internal


def _startable_together(
    internal_waits: set[tuple[str, str | None]],
    wait_targets: dict[tuple[str, str | None], tuple[QueueEntry, ...]],
    inbox: set[tuple[str, str | None]],
) -> set[tuple[str, str | None]]:
    """先行が既に処理中のWIは、その担当が終えるまで始められないため除く。  pyfltr: allow-comment"""
    together = internal_waits & inbox
    while removed := {
        key
        for key in together
        for target in wait_targets[key]
        if (pair := (target.filename, target.target_repo)) not in inbox or (pair in internal_waits and pair not in together)
    }:
        together -= removed
    return together


def _indexed_record(entry: IndexedEntry) -> _wi_entries.EntryRecord:
    from_metadata = entry.metadata.get("target_repo")
    repo = from_metadata if isinstance(from_metadata, str) and from_metadata else "(unknown)"
    parsed = None if entry.parsed.frontmatter_broken else (entry.metadata, entry.body)
    return (entry.path, repo, EntryText.from_parsed(entry.text, parsed), entry.state, entry.kind)


def snapshot_from_index(
    entries: list[IndexedEntry], *, resolver_cache: dict[str, str | None] | None = None
) -> tuple[_wi_entries.EntryRecord, ...]:
    """終了項目の本文は依存先と判明するまで読み込まない。  pyfltr: allow-comment"""
    active = [entry for entry in entries if entry.state in WI_PROCESSABLE_STATES]
    include_held = any(
        entry.kind == WI_TYPE_AWI and entry.state == WI_STATE_INBOX and is_when_idle(entry.metadata) for entry in active
    )
    sources = [*active, *(entry for entry in entries if entry.state == WI_STATE_HOLD)] if include_held else active
    resolver_cache = {} if resolver_cache is None else resolver_cache
    dependency_names: set[str] = set()
    for entry in sources:
        schedule = entry.metadata.get("queue_schedule")
        legacy = schedule.get("dependency") if isinstance(schedule, dict) else None
        dependency_names.update(
            _dependency_names(entry.metadata, legacy if isinstance(legacy, dict) else None, resolver_cache) or ()
        )
    terminal = (
        entry
        for entry in entries
        if entry.state in (WI_STATE_ADOPTED, WI_STATE_REJECTED) and entry.path.name in dependency_names
    )
    return tuple(_indexed_record(entry) for entry in (*sources, *terminal))


def _legacy_dependency_is_satisfied(
    entry: QueueEntry,
    *,
    all_active: tuple[QueueEntry, ...],
    terminal: tuple[QueueEntry, ...],
    target_active: tuple[QueueEntry, ...],
    now: datetime.datetime,
    resolver_cache: dict[str, str | None],
) -> bool | None:
    parsed = parse_frontmatter(entry.text)
    if parsed is not None and "depends_on" in parsed[0]:
        return None
    legacy = entry.legacy_dependency
    if legacy is None:
        return None
    kind = legacy.get("kind")
    if kind in (None, "none", "entries"):
        return None
    if kind == "external-user":
        filename = legacy.get("uwi_filename")
        if not isinstance(filename, str):
            return False
        target = next(
            (candidate for candidate in (*all_active, *terminal) if candidate.filename == filename),
            None,
        )
        return target is not None and target.kind == WI_TYPE_UWI and target.uwi_answered is True
    if kind == "external-upstream":
        recheck_after = _parse_legacy_recheck_after(legacy.get("recheck_after"))
        return recheck_after is not None and recheck_after <= now
    if kind == "inbox-empty":
        return not any(candidate.filename != entry.filename for candidate in target_active)
    if kind == "external-repo-entry":
        filenames = legacy.get("filenames")
        target_repo = legacy.get("target_repo")
        dependency_repo = _normalized_repo_or_none(
            target_repo if isinstance(target_repo, str) else None,
            resolver_cache,
        )
        if not isinstance(filenames, list) or any(not isinstance(value, str) for value in filenames) or dependency_repo is None:
            return False
        terminal_pairs = {(candidate.filename, candidate.target_repo) for candidate in terminal}
        active_pairs = {(candidate.filename, candidate.target_repo) for candidate in all_active}
        return all(
            (filename, dependency_repo) in terminal_pairs and (filename, dependency_repo) not in active_pairs
            for filename in filenames
        )
    return False


def _cycle_members(graph: dict[str, tuple[str, ...]]) -> set[str]:
    """依存グラフ内で循環に属する全項目名を返す。"""
    visiting: set[str] = set()
    visited: set[str] = set()
    cyclic: set[str] = set()

    def visit(node: str, path: tuple[str, ...]) -> None:
        if node in visiting:
            cyclic.update(path[path.index(node) :])
            return
        if node in visited:
            return
        visiting.add(node)
        for dependency in graph.get(node, ()):
            if dependency in graph:
                visit(dependency, (*path, dependency))
        visiting.remove(node)
        visited.add(node)

    for node in graph:
        visit(node, (node,))
    return cyclic


def _entries_by_filename(entries: Iterable[QueueEntry]) -> dict[str, tuple[QueueEntry, ...]]:
    grouped: dict[str, list[QueueEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.filename, []).append(entry)
    return {filename: tuple(group) for filename, group in grouped.items()}


def _dependency_targets(
    entry: QueueEntry,
    dependency: str,
    entries_by_name: dict[str, tuple[QueueEntry, ...]],
) -> tuple[QueueEntry, ...]:
    candidates = entries_by_name.get(dependency, ())
    same_repo = tuple(candidate for candidate in candidates if candidate.target_repo == entry.target_repo)
    return same_repo or candidates


def _repository_comparison_names(
    all_active: tuple[QueueEntry, ...],
    terminal: tuple[QueueEntry, ...],
    dependency_map: dict[str, tuple[str, ...] | None],
    dependency_names: set[str],
) -> tuple[set[str], set[str]]:
    """同名候補の優先には依存元も、旧repo指定の照合には依存先だけが必要。  pyfltr: allow-comment"""
    counts = Counter(entry.filename for entry in (*all_active, *terminal) if entry.filename in dependency_names)
    ambiguous = {name for name, count in counts.items() if count > 1}
    names = set(ambiguous)
    for entry in all_active:
        legacy = entry.legacy_dependency
        if legacy is not None and legacy.get("kind") == "external-repo-entry" and not _has_explicit_dependencies(entry):
            names.update(dependency_map.get(entry.filename) or ())
    return names, ambiguous


def _idle_mark(kind: str | None, text: str) -> bool:
    parsed = parse_frontmatter(text) if kind == WI_TYPE_AWI and WI_WHEN_IDLE_KEY in text else None
    return parsed is not None and is_when_idle(parsed[0])


def _idle_candidates(
    snapshot: tuple[_wi_entries.EntryRecord, ...],
    canonical_repo: str | None,
    eligible: set[tuple[str, str | None]],
    resolver_cache: dict[str, str | None],
) -> dict[tuple[str, str | None], str]:
    idle: dict[tuple[str, str | None], str] = {}
    eligible_names = {name for name, _ in eligible}
    for path, entry_repo, text, state, kind in snapshot:
        if path.name not in eligible_names:
            continue
        if state != WI_STATE_INBOX or not _idle_mark(kind, text) or _wi_filters.merge_branch_of_text(kind, text):
            continue
        repo = _normalized_repo_or_none(entry_repo, resolver_cache)
        if repo is None or (canonical_repo is not None and repo != canonical_repo):
            continue
        for key in ((path.name, repo), (path.name, entry_repo)):
            if key in eligible:
                idle[key] = repo
    return idle


def _idle_prerequisites(
    snapshot: tuple[_wi_entries.EntryRecord, ...],
    deferred: dict[tuple[str, str | None], str],
    resolver_cache: dict[str, str | None],
) -> set[tuple[str, str | None]]:
    deferred_keys = {(name, repo) for (name, _), repo in deferred.items()}
    by_name: dict[str, list[_wi_entries.EntryRecord]] = {}
    pending = []
    for row in snapshot:
        path, _, text, state, kind = row
        if kind is None:
            continue
        by_name.setdefault(path.name, []).append(row)
        if state in WI_ACTIVE_STATES and not _idle_mark(kind, text) and ("depends_on" in text or "queue_schedule" in text):
            pending.append(row)
    visited: set[pathlib.Path] = set()
    needed: set[tuple[str, str | None]] = set()
    while pending:
        path, raw_repo, text, _, kind = pending.pop()
        if path in visited:
            continue
        visited.add(path)
        source_repo = _normalized_repo_or_none(raw_repo, resolver_cache)
        dependencies = _effective_dependencies(_queue_entry(path, raw_repo, text, kind), resolver_cache) or ()
        for name in dependencies:
            targets = by_name.get(name, ())
            same_repo = [target for target in targets if _normalized_repo_or_none(target[1], resolver_cache) == source_repo]
            for target in same_repo or targets:
                if target[3] not in WI_ACTIVE_STATES:
                    continue
                key = (name, _normalized_repo_or_none(target[1], resolver_cache))
                if key in deferred_keys:
                    needed.add(key)
                if target[0] not in visited:
                    pending.append(target)
    return needed


def _apply_when_idle(
    snapshot: tuple[_wi_entries.EntryRecord, ...],
    deferred: dict[tuple[str, str | None], str],
    ready: set[tuple[str, str | None]],
    sibling_ready_names: frozenset[str],
    resolver_cache: dict[str, str | None],
) -> set[tuple[str, str | None]]:
    repos = set(deferred.values())
    blockers = set()
    for path, raw_repo, text, state, kind in snapshot:
        if kind == WI_TYPE_AWI:
            if state != WI_STATE_INBOX or _idle_mark(kind, text):
                continue
            repo = _normalized_repo_or_none(raw_repo, resolver_cache)
            if repo in repos and (
                path.name in sibling_ready_names or (path.name, repo) in ready or (path.name, raw_repo) in ready
            ):
                blockers.add(repo)
        elif kind == WI_TYPE_UWI and state == WI_STATE_INBOX:
            repo = _normalized_repo_or_none(raw_repo, resolver_cache)
            if repo in repos and not _is_uwi_report(text) and _has_pending_user_post(text):
                blockers.add(repo)
    if not blockers:
        return set()
    needed = _idle_prerequisites(snapshot, deferred, resolver_cache)
    return {key for key, repo in deferred.items() if repo in blockers and (key[0], repo) not in needed}


def calculate_readiness(
    private_notes: pathlib.Path,
    target_repo: str | None,
    *,
    now: datetime.datetime | None = None,
    snapshot: tuple[_wi_entries.EntryRecord, ...] | None = None,
    texts: EntryTexts | None = None,
    branch_settings: _wi_branches.Registry | None = None,
    target_branch: str | None = None,
    resolver_cache: dict[str, str | None] | None = None,
    _raw_readiness: bool = False,
) -> ReadinessResult:
    if now is None:
        now = datetime.datetime.now(datetime.UTC)
    if now.tzinfo is None:
        raise ValueError("nowはタイムゾーン付き日時で指定してください")
    if snapshot is None:
        snapshot = tuple(_wi_entries.iter_entries(private_notes, WI_STATES, None, texts=texts))
    now_utc = now.astimezone(datetime.UTC)
    resolver_cache = {} if resolver_cache is None else resolver_cache
    canonical_target = _normalized_repo_or_none(target_repo, resolver_cache)
    all_active = tuple(
        _queue_entry(path, repo, text, kind) for path, repo, text, state, kind in snapshot if state in WI_PROCESSABLE_STATES
    )
    all_dependency_map = {
        entry.filename: _effective_dependencies(entry, resolver_cache) for entry in all_active if not entry.frontmatter_broken
    }
    dependency_names = {
        dependency for dependencies in all_dependency_map.values() if dependencies is not None for dependency in dependencies
    }
    terminal = tuple(
        _queue_entry(path, repo, text, kind)
        for path, repo, text, state, kind in snapshot
        if state in (WI_STATE_ADOPTED, WI_STATE_REJECTED) and path.name in dependency_names
    )
    missing = dependency_names.difference(entry.filename for entry in (*all_active, *terminal))
    for record in wi_archive.records(private_notes, missing).values():
        data = record.metadata
        text = EntryText.from_parsed("", (data, ""))
        archived = _queue_entry(private_notes / record.path, data["target_repo"], text, data["type"])
        terminal += (dataclasses.replace(archived, uwi_answered=record.answered),)
    compared, ambiguous = _repository_comparison_names(all_active, terminal, all_dependency_map, dependency_names)

    def normalized(entry: QueueEntry, *, needed: bool) -> QueueEntry:
        if not needed:
            return entry
        repo = _normalized_repo_or_none(entry.target_repo, resolver_cache)
        return entry if repo == entry.target_repo else dataclasses.replace(entry, target_repo=repo)

    all_active = tuple(
        normalized(
            entry,
            needed=target_repo is not None
            or entry.filename in compared
            or any(name in ambiguous for name in all_dependency_map.get(entry.filename) or ())
            or (branch_settings is not None and _wi_branches.stored(entry.text) is not None),
        )
        for entry in all_active
    )
    terminal = tuple(normalized(entry, needed=entry.filename in compared) for entry in terminal)
    active = (
        all_active
        if target_repo is None
        else tuple(
            entry
            for entry in all_active
            if entry.frontmatter_broken
            or (
                canonical_target is not None
                and entry.target_repo == canonical_target
                and (
                    target_branch is None
                    or _wi_branches.matches(entry.text, entry.target_repo, target_branch, branch_settings or {})
                )
            )
        )
    )
    existing_repairs = {
        (entry.repair_target_filename, entry.repair_kind)
        for entry in all_active
        if entry.kind == WI_TYPE_UWI and entry.uwi_answered is False
    }
    entries_by_name = _entries_by_filename((*all_active, *terminal))
    active_pairs = {(entry.filename, entry.target_repo) for entry in all_active}
    target_pairs = {(entry.filename, entry.target_repo) for entry in active}
    cooldown_values: dict[str, str] = {}
    invalid_cooldowns: set[str] = set()
    cooldown_pending: set[str] = set()
    for entry in active:
        if entry.frontmatter_broken or not entry.cooldown_present:
            continue
        parsed_cooldown = applicable_cooldown_until(entry.kind, entry.cooldown_until)
        if parsed_cooldown is None:
            invalid_cooldowns.add(entry.filename)
        elif parsed_cooldown.astimezone(datetime.UTC) > now_utc:
            cooldown_pending.add(entry.filename)
            assert isinstance(entry.cooldown_until, str)
            cooldown_values[entry.filename] = entry.cooldown_until

    deferred = cooldown_pending
    broken = tuple(sorted(entry.filename for entry in active if entry.frontmatter_broken))
    broken_needs_uwi = tuple(name for name in broken if (name, "frontmatter") not in existing_repairs)

    dependency_map = {
        entry.filename: _effective_dependencies(entry, resolver_cache) for entry in active if not entry.frontmatter_broken
    }
    all_entries_by_name = {entry.filename: entry for entry in (*all_active, *terminal)}
    invalid_external_user_targets: set[str] = set()
    for entry in active:
        if _has_explicit_dependencies(entry):
            continue
        legacy = entry.legacy_dependency
        if legacy is None or legacy.get("kind") != "external-user":
            continue
        filename = legacy.get("uwi_filename")
        target = all_entries_by_name.get(filename) if isinstance(filename, str) else None
        if target is not None and target.kind != WI_TYPE_UWI:
            invalid_external_user_targets.add(entry.filename)
    invalid = tuple(
        sorted(
            ({name for name, dependencies in dependency_map.items() if dependencies is None} | invalid_external_user_targets)
            - deferred
        )
    )
    graph = {name: dependencies for name, dependencies in dependency_map.items() if dependencies is not None}
    self_dependencies = tuple(
        sorted(name for name, dependencies in graph.items() if name in dependencies and name not in deferred)
    )
    missing_dependencies = tuple(
        sorted(
            {
                entry.filename
                for entry in active
                if entry.filename in graph
                and entry.filename not in deferred
                and any(not _dependency_targets(entry, dependency, entries_by_name) for dependency in graph[entry.filename])
            }
        )
    )
    all_graph = {name: dependencies for name, dependencies in all_dependency_map.items() if dependencies is not None}
    cyclic = tuple(sorted((set(_cycle_members(all_graph)) & set(dependency_map)) - deferred))
    unregistered_branches: set[str] = set()
    unconfirmed_branches: set[str] = set()
    if branch_settings is not None:
        for entry in active:
            if entry.frontmatter_broken:
                continue
            registration = _wi_branches.registration(entry.text, entry.target_repo, branch_settings)
            if registration == "unregistered":
                unregistered_branches.add(entry.filename)
            elif registration in {"unconfigured", "unreadable"}:
                unconfirmed_branches.add(entry.filename)
    permanently_blocked = {
        *broken,
        *invalid,
        *self_dependencies,
        *missing_dependencies,
        *cyclic,
        *invalid_cooldowns,
        *unregistered_branches,
    }
    ready: set[tuple[str, str | None]] = set()
    blocked: list[str] = []
    unanswered_uwi_waits: set[str] = set()
    internal_wait_targets: dict[tuple[str, str | None], tuple[QueueEntry, ...]] = {}
    unconfirmed_wait_targets: dict[tuple[str, str | None], tuple[QueueEntry, ...]] = {}
    for entry in active:
        if entry.filename in deferred:
            blocked.append(entry.filename)
            continue
        if entry.filename in permanently_blocked or (entry.kind == WI_TYPE_UWI and entry.uwi_answered is False):
            blocked.append(entry.filename)
            continue
        waiting_targets = tuple(
            target
            for dependency in graph.get(entry.filename, ())
            for target in _dependency_targets(entry, dependency, entries_by_name)
            if (target.filename, target.target_repo) in active_pairs
        )
        legacy_satisfied = _legacy_dependency_is_satisfied(
            entry,
            all_active=all_active,
            terminal=terminal,
            target_active=active,
            now=now_utc,
            resolver_cache=resolver_cache,
        )
        if _has_explicit_dependencies(entry):
            waiting = bool(waiting_targets)
        else:
            waiting = legacy_satisfied is False or any(
                not (target.kind == WI_TYPE_UWI and target.uwi_answered is True) for target in waiting_targets
            )
        key = (entry.filename, entry.target_repo)
        unconfirmed = entry.filename in unconfirmed_branches
        if not waiting:
            if unconfirmed:
                blocked.append(entry.filename)
            else:
                ready.add(key)
            continue
        blocked.append(entry.filename)
        if any(
            target.kind == WI_TYPE_UWI and target.uwi_answered is False and not _is_uwi_report(target.text)
            for target in waiting_targets
        ):
            unanswered_uwi_waits.add(entry.filename)
        if unconfirmed:
            unconfirmed_wait_targets[key] = waiting_targets
        elif waiting_targets and all(
            target.target_repo == entry.target_repo and (target.filename, target.target_repo) in target_pairs
            for target in waiting_targets
        ):
            internal_wait_targets[key] = waiting_targets
    internal_waits = _internal_dependency_waits(internal_wait_targets, ready)
    idle_pending: set[tuple[str, str | None]] = set()
    if not _raw_readiness:
        deferred_idle = _idle_candidates(snapshot, canonical_target, ready | internal_waits, resolver_cache)
        if deferred_idle:
            settings = (branch_settings or {}).get(canonical_target or "")
            sibling_ready_names = (
                frozenset(
                    name
                    for sibling in settings.branches
                    if sibling != target_branch
                    for name in calculate_readiness(
                        private_notes,
                        canonical_target,
                        now=now,
                        snapshot=snapshot,
                        texts=texts,
                        branch_settings=branch_settings,
                        target_branch=sibling,
                        resolver_cache=resolver_cache,
                        _raw_readiness=True,
                    ).ready
                )
                if target_branch is not None and settings is not None
                else frozenset()
            )
            idle_pending = _apply_when_idle(snapshot, deferred_idle, ready, sibling_ready_names, resolver_cache)
            if idle_pending:
                ready.difference_update(idle_pending)
                internal_waits = _internal_dependency_waits(
                    {key: targets for key, targets in internal_wait_targets.items() if key not in idle_pending},
                    ready,
                )
                blocked.extend({name for name, _ in idle_pending} - set(blocked))
    eligible = ready | internal_waits
    inbox: set[tuple[str, str | None]] = {
        (path.name, repo) for path, repo, _text, state, _kind in snapshot if state == WI_STATE_INBOX
    }
    return ReadinessResult(
        ready=tuple(sorted({name for name, _repo in ready})),
        blocked=tuple(sorted(blocked)),
        internal_dependency_waits=tuple(sorted(name for name, _repo in internal_waits)),
        frontmatter_broken=broken,
        frontmatter_broken_needs_uwi=broken_needs_uwi,
        invalid_dependencies=invalid,
        missing_dependencies=missing_dependencies,
        self_dependencies=self_dependencies,
        cyclic_dependencies=cyclic,
        cooldown_pending=tuple(sorted(cooldown_pending)),
        when_idle_pending=tuple(sorted({name for name, _ in idle_pending})),
        invalid_cooldowns=tuple(sorted(invalid_cooldowns)),
        cooldown_values=tuple(sorted(cooldown_values.items())),
        unregistered_branches=tuple(sorted(unregistered_branches)),
        unconfirmed_branches=frozenset(unconfirmed_branches),
        unconfirmed_dependency_waits=tuple(
            (
                name,
                "dependency-unmet-internal"
                if targets and all(target.target_repo == repo and (target.filename, repo) in eligible for target in targets)
                else "dependency-unmet-external",
            )
            for (name, repo), targets in unconfirmed_wait_targets.items()
        ),
        unanswered_uwi_waits=frozenset(unanswered_uwi_waits),
        internal_prerequisites=tuple(
            sorted(
                (name, tuple(dict.fromkeys(target.filename for target in targets)))
                for (name, repo), targets in internal_wait_targets.items()
                if (name, repo) in internal_waits
            )
        ),
        startable_together=frozenset(name for name, _repo in _startable_together(internal_waits, internal_wait_targets, inbox)),
    )
