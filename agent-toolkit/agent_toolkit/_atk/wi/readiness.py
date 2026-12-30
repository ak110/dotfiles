import dataclasses
import datetime
import functools
import pathlib
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import release_wait, rework
from agent_toolkit._atk.wi import sections as _wi_sections
from agent_toolkit._atk.wi.constants import (
    WI_ACTIVE_STATES,
    WI_COOLDOWN_RECHECK_KEY,
    WI_OBSERVED_BY_KEY,
    WI_OBSERVES_BRANCH_KEY,
    WI_OBSERVES_KEY,
    WI_PROCESSABLE_STATES,
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_STATES,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.entry_index import IndexedEntry
from agent_toolkit._atk.wi.entry_text import EntryText, EntryTexts, parse_frontmatter
from agent_toolkit._atk.wi.frontmatter import has_merge_branch
from agent_toolkit._atk.wi.uwi_scan import REPLY_ORIGIN
from agent_toolkit._atk.wi.uwi_scan import is_report as _is_uwi_report
from agent_toolkit._atk.wi.uwi_scan import is_uwi_answered as _is_uwi_answered
from agent_toolkit._atk.wi.uwi_scan import reply_unfinished as _reply_unfinished
from agent_toolkit._common import display_time, wi_archive
from agent_toolkit._git import remote as _git_remote

RELEASE_WAIT_LIMIT = datetime.timedelta(days=7)
"""別の場所からの公開を取得していない時や、公開の前にコミットを作り直した時は、手元の判定が公開待ちのまま変わらない。
pyfltr: allow-comment(判断の理由)
"""
RELEASE_WAIT = "release-pending"
REWORK_WAIT = "rework-elsewhere"


@dataclasses.dataclass(frozen=True)
class QueueEntry:
    filename: str
    in_inbox: bool
    text: str
    kind: str | None
    target_repo: str | None
    uwi_answered: bool | None
    frontmatter_broken: bool
    cooldown_present: bool
    cooldown_until: object | None
    legacy_dependency: dict[str, object] | None


@dataclasses.dataclass(frozen=True)
class ReadinessResult:
    ready: tuple[str, ...] = ()
    blocked: tuple[str, ...] = ()
    internal_dependency_waits: tuple[str, ...] = ()
    frontmatter_broken: tuple[str, ...] = ()
    invalid_dependencies: tuple[str, ...] = ()
    missing_dependencies: tuple[str, ...] = ()
    self_dependencies: tuple[str, ...] = ()
    cyclic_dependencies: tuple[str, ...] = ()
    cooldown_pending: tuple[str, ...] = ()
    invalid_cooldowns: tuple[str, ...] = ()
    cooldown_values: tuple[tuple[str, str], ...] = ()
    unregistered_branches: tuple[str, ...] = ()
    unconfirmed_branches: frozenset[str] = frozenset()
    unconfirmed_dependency_waits: tuple[tuple[str, str], ...] = ()
    unanswered_uwi_waits: frozenset[str] = frozenset()
    release_waits: frozenset[str] = frozenset()
    rework_waits: frozenset[str] = frozenset()
    internal_prerequisites: tuple[tuple[str, tuple[str, ...]], ...] = ()
    startable_together: frozenset[str] = frozenset()

    @functools.cached_property
    def blocked_reasons(self) -> dict[str, str]:
        internal = set(self.internal_dependency_waits)
        reasons = {
            filename: "dependency-unmet-internal" if filename in internal else "dependency-unmet-external"
            for filename in self.blocked
            if filename not in self.unconfirmed_branches
        }
        reasons.update(self.unconfirmed_dependency_waits)
        reasons.update(dict.fromkeys(self.release_waits, RELEASE_WAIT))
        reasons.update(dict.fromkeys(self.rework_waits, REWORK_WAIT))
        for reason, filenames in (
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


def _normalized_repo_or_none(
    value: str | None,
    resolver_cache: dict[str, str | None] | None = None,
) -> str | None:
    """解析できない値はNoneを返す。
    frontmatterが破損したエントリや対象リポジトリ未設定のエントリが1件でもあるとキュー全体の読み込みが失敗するため、
    そのエントリだけを依存判定の対象外にする。 pyfltr: allow-comment(判断の理由)
    """
    if not value:
        return None
    if resolver_cache is None:
        resolver_cache = {}
    if value not in resolver_cache:
        resolver_cache[value] = _git_remote.resolve_repo_identifier(value)
    return resolver_cache[value]


def _queue_entry(
    path: pathlib.Path,
    entry_repo: str,
    text: str,
    entry_type: str | None,
    *,
    in_inbox: bool = False,
) -> QueueEntry:
    text = text if isinstance(text, EntryText) else EntryText(text)
    parsed = parse_frontmatter(text)
    frontmatter_broken = parsed is None
    data = parsed[0] if parsed is not None else {}
    schedule = data.get("queue_schedule")
    legacy_dependency = schedule.get("dependency") if isinstance(schedule, dict) else None
    cooldown = data.get("cooldown_until")
    return QueueEntry(
        filename=path.name,
        in_inbox=in_inbox,
        text=text,
        kind=entry_type,
        target_repo=entry_repo,
        uwi_answered=(
            _is_uwi_answered(text) or _reply_unfinished(str(data.get("state")), data, text)
            if entry_type == WI_TYPE_UWI
            else None
        ),
        frontmatter_broken=frontmatter_broken,
        cooldown_present="cooldown_until" in data,
        cooldown_until=cooldown,
        legacy_dependency=legacy_dependency if isinstance(legacy_dependency, dict) else None,
    )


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
            or display_time.parse_aware(recheck_after) is None
        ):
            return None
        return ()
    if kind == "inbox-empty":
        return ()
    return None


def _release_checks(
    names: Iterable[str], metadata_of: Callable[[str], Mapping[str, object]], *, own: str | None = None
) -> list[str]:
    pending = list(names)
    seen = {own, *pending}
    found = []
    while pending:
        name = metadata_of(pending.pop()).get(WI_OBSERVED_BY_KEY)
        if isinstance(name, str) and name not in seen:
            seen.add(name)
            found.append(name)
            pending.append(name)
    return found


def _has_explicit_dependencies(entry: QueueEntry) -> bool:
    parsed = parse_frontmatter(entry.text)
    return parsed is not None and "depends_on" in parsed[0]


def applicable_cooldown_until(kind: str | None, value: object) -> datetime.datetime | None:
    return display_time.parse_aware(value) if kind == WI_TYPE_AWI else None


def _can_become_candidate(entry: QueueEntry) -> bool:
    if entry.kind != WI_TYPE_UWI:
        return True
    return entry.uwi_answered is True


def _replies_in_progress(snapshot: Iterable[_wi_entries.EntryRecord]) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path, _repo, text, state, kind in snapshot:
        if kind == WI_TYPE_UWI and state == WI_STATE_PROCESSING:
            for line in text.splitlines():
                if line.startswith(REPLY_ORIGIN):
                    found.setdefault(line.removeprefix(REPLY_ORIGIN).strip(), set()).add(path.name)
    return found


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


def active_dependency_names(
    metadata: Iterable[dict[str, object]], *, resolver_cache: dict[str, str | None] | None = None
) -> set[str]:
    resolver_cache = {} if resolver_cache is None else resolver_cache
    names: set[str] = set()
    for data in metadata:
        schedule = data.get("queue_schedule")
        legacy = schedule.get("dependency") if isinstance(schedule, dict) else None
        names.update(_dependency_names(data, legacy if isinstance(legacy, dict) else None, resolver_cache) or ())
    return names


def dependency_names(entries: list[IndexedEntry], *, resolver_cache: dict[str, str | None] | None = None) -> set[str]:
    active = (entry.metadata for entry in entries if entry.state in WI_PROCESSABLE_STATES)
    names = active_dependency_names(active, resolver_cache=resolver_cache)
    metadata = {entry.path.name: entry.metadata for entry in entries}
    names.update(_release_checks(names, lambda name: metadata.get(name, {})))
    return names


def snapshot_from_index(
    entries: list[IndexedEntry], *, resolver_cache: dict[str, str | None] | None = None
) -> tuple[_wi_entries.EntryRecord, ...]:
    active = [entry for entry in entries if entry.state in WI_PROCESSABLE_STATES]
    needed = dependency_names(entries, resolver_cache=resolver_cache)
    others = (entry for entry in entries if entry.state not in WI_PROCESSABLE_STATES and entry.path.name in needed)
    return tuple(_indexed_record(entry) for entry in (*active, *others))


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
        recheck_after = display_time.parse_aware(legacy.get("recheck_after"))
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


class _ReleaseWaits:
    def __init__(self, branch_settings: _wi_branches.Registry | None, resolver_cache: dict[str, str | None]) -> None:
        self._given_branches = branch_settings
        self._resolver_cache = resolver_cache

    @functools.cached_property
    def _worktrees(self) -> dict[str, pathlib.Path]:
        try:
            settings = config_settings.repository_settings(check_paths=False, read_only=True)
        except OSError, UnicodeError, ValueError:
            return {}
        return {repo: pathlib.Path(path) for repo, item in settings.items() if (path := item.get("path"))}

    @functools.cached_property
    def _branches(self) -> _wi_branches.Registry:
        return _wi_branches.registry() if self._given_branches is None else self._given_branches

    def awaits_release(self, entry: QueueEntry, source: QueueEntry | None, now: datetime.datetime) -> bool:
        """手元で確かめられない時まで待たせると、確認が候補に出なくなる。 pyfltr: allow-comment(判断の理由)"""
        if source is None:
            return False
        original = (parse_frontmatter(source.text) or ({}, ""))[0]
        metadata = (parse_frontmatter(entry.text) or ({}, ""))[0]
        if original.get("state") != WI_STATE_ADOPTED:
            return False
        due = display_time.parse_aware(metadata.get("cooldown_until")) or display_time.parse_aware(original.get("adopted_at"))
        if due is not None and now - due > RELEASE_WAIT_LIMIT:
            return False
        repo = _normalized_repo_or_none(source.target_repo, self._resolver_cache)
        worktree = None if repo is None else self._worktrees.get(repo)
        commits = _wi_sections.adopted_commits(source.text)
        if repo is None or worktree is None or not worktree.is_dir() or not commits:
            return False
        branch = metadata.get(WI_OBSERVES_BRANCH_KEY)
        base = branch if isinstance(branch, str) else _wi_branches.effective(source.text, repo, self._branches)
        return release_wait.awaits_release(worktree, commits, base_branch=base)


def _repository_comparison_names(
    all_active: tuple[QueueEntry, ...],
    inactive: tuple[QueueEntry, ...],
    dependency_map: dict[str, tuple[str, ...] | None],
    dependency_names: set[str],
) -> tuple[set[str], set[str]]:
    counts = Counter(entry.filename for entry in (*all_active, *inactive) if entry.filename in dependency_names)
    ambiguous = {name for name, count in counts.items() if count > 1}
    names = set(ambiguous)
    for entry in all_active:
        legacy = entry.legacy_dependency
        if legacy is not None and legacy.get("kind") == "external-repo-entry" and not _has_explicit_dependencies(entry):
            names.update(dependency_map.get(entry.filename) or ())
    return names, ambiguous


@dataclasses.dataclass(frozen=True)
class PreparedQueue:
    active: tuple[QueueEntry, ...]
    by_repo: dict[str | None, list[QueueEntry]]
    terminal: tuple[QueueEntry, ...]
    grouped: dict[str, tuple[QueueEntry, ...]]
    by_name: dict[str, QueueEntry]
    dependencies: Callable[[QueueEntry], tuple[str, ...] | None]
    held: set[tuple[str, str | None]]
    unfinished: set[tuple[str, str | None]]
    cycles: set[str]
    replies: dict[str, set[str]]


def prepare_queue(
    private_notes: pathlib.Path,
    snapshot: tuple[_wi_entries.EntryRecord, ...],
    branch_settings: _wi_branches.Registry | None,
    resolver_cache: dict[str, str | None],
    *,
    by_repository: bool,
) -> PreparedQueue:
    all_active = tuple(
        _queue_entry(path, repo, text, kind, in_inbox=state == WI_STATE_INBOX)
        for path, repo, text, state, kind in snapshot
        if state in WI_PROCESSABLE_STATES
    )
    saved = {path.name: (state, text) for path, _repo, text, state, _kind in snapshot}

    @functools.cache
    def metadata_of(name: str) -> Mapping[str, object]:
        if name in saved:
            return (parse_frontmatter(saved[name][1]) or ({}, ""))[0]
        record = wi_archive.records(private_notes, {name}).get(name)
        return {} if record is None else record.metadata

    def effective_dependencies(entry: QueueEntry) -> tuple[str, ...] | None:
        dependencies = _effective_dependencies(entry, resolver_cache)
        if not dependencies or WI_COOLDOWN_RECHECK_KEY not in (parse_frontmatter(entry.text) or ({}, ""))[0]:
            return dependencies
        checks = _release_checks(dependencies, metadata_of, own=entry.filename)
        unfinished = (name for name in checks if name in saved and saved[name][0] in WI_ACTIVE_STATES)
        return tuple(dict.fromkeys((*dependencies, *unfinished)))

    all_dependency_map = {entry.filename: effective_dependencies(entry) for entry in all_active if not entry.frontmatter_broken}
    dependency_names = {
        dependency for dependencies in all_dependency_map.values() if dependencies is not None for dependency in dependencies
    }
    terminal = tuple(
        _queue_entry(path, repo, text, kind)
        for path, repo, text, state, kind in snapshot
        if state in (WI_STATE_ADOPTED, WI_STATE_REJECTED) and path.name in dependency_names
    )
    held = tuple(
        _queue_entry(path, repo, text, kind)
        for path, repo, text, state, kind in snapshot
        if state == WI_STATE_HOLD and path.name in dependency_names
    )
    missing = dependency_names.difference(entry.filename for entry in (*all_active, *held, *terminal))
    for record in wi_archive.records(private_notes, missing).values():
        data = record.metadata
        text = EntryText.from_parsed("", (data, ""))
        archived = _queue_entry(private_notes / record.path, data["target_repo"], text, data["type"])
        terminal += (dataclasses.replace(archived, uwi_answered=record.answered),)
    compared, ambiguous = _repository_comparison_names(all_active, (*held, *terminal), all_dependency_map, dependency_names)

    @functools.cache
    def remote_only(value: str) -> str:
        try:
            return _git_remote.normalize_remote_url(value)
        except ValueError:
            return value

    def normalized(entry: QueueEntry, *, needed: bool) -> QueueEntry:
        if needed or not entry.target_repo:
            repo = _normalized_repo_or_none(entry.target_repo, resolver_cache)
        else:
            repo = remote_only(entry.target_repo)
        return entry if repo == entry.target_repo else dataclasses.replace(entry, target_repo=repo)

    all_active = tuple(
        normalized(
            entry,
            needed=by_repository
            or entry.filename in compared
            or any(name in ambiguous for name in all_dependency_map.get(entry.filename) or ())
            or (branch_settings is not None and _wi_branches.stored(entry.text) is not None),
        )
        for entry in all_active
    )
    held = tuple(normalized(entry, needed=entry.filename in compared) for entry in held)
    terminal = tuple(normalized(entry, needed=entry.filename in compared) for entry in terminal)
    grouped = _entries_by_filename((*all_active, *held, *terminal))
    held_pairs = {(entry.filename, entry.target_repo) for entry in held}
    by_repo: dict[str | None, list[QueueEntry]] = {}
    if by_repository and not any(entry.frontmatter_broken for entry in all_active):
        for entry in all_active:
            by_repo.setdefault(entry.target_repo, []).append(entry)
    return PreparedQueue(
        active=all_active,
        by_repo=by_repo,
        terminal=terminal,
        grouped=grouped,
        by_name={name: group[-1] for name, group in grouped.items()},
        dependencies=effective_dependencies,
        held=held_pairs,
        unfinished={(entry.filename, entry.target_repo) for entry in all_active} | held_pairs,
        cycles=_cycle_members({name: deps for name, deps in all_dependency_map.items() if deps is not None}),
        replies=_replies_in_progress(snapshot),
    )


def calculate_readiness(
    private_notes: pathlib.Path,
    target_repo: str | None,
    *,
    now: datetime.datetime | None = None,
    snapshot: tuple[_wi_entries.EntryRecord, ...] | PreparedQueue | None = None,
    texts: EntryTexts | None = None,
    branch_settings: _wi_branches.Registry | None = None,
    target_branch: str | None = None,
    resolver_cache: dict[str, str | None] | None = None,
    landing_together: Mapping[str, Collection[str]] | None = None,
) -> ReadinessResult:
    if now is None:
        now = datetime.datetime.now(datetime.UTC)
    if now.tzinfo is None:
        raise ValueError("nowはタイムゾーン付き日時で指定してください")
    if snapshot is None:
        snapshot = tuple(_wi_entries.iter_entries(private_notes, WI_STATES, None, texts=texts, archive_states=()))
    now_utc = now.astimezone(datetime.UTC)
    resolver_cache = {} if resolver_cache is None else resolver_cache
    canonical_target = _normalized_repo_or_none(target_repo, resolver_cache)
    queue = (
        snapshot
        if isinstance(snapshot, PreparedQueue)
        else prepare_queue(private_notes, snapshot, branch_settings, resolver_cache, by_repository=target_repo is not None)
    )
    all_active = queue.active
    candidates = all_active if not queue.by_repo else queue.by_repo.get(canonical_target, ())
    active = (
        all_active
        if target_repo is None
        else tuple(
            entry
            for entry in candidates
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
        elif parsed_cooldown > now_utc:
            cooldown_pending.add(entry.filename)
            assert isinstance(entry.cooldown_until, str)
            cooldown_values[entry.filename] = entry.cooldown_until

    deferred = cooldown_pending
    broken = tuple(sorted(entry.filename for entry in active if entry.frontmatter_broken))

    dependency_map = {entry.filename: queue.dependencies(entry) for entry in active if not entry.frontmatter_broken}
    invalid_external_user_targets: set[str] = set()
    for entry in active:
        if _has_explicit_dependencies(entry):
            continue
        legacy = entry.legacy_dependency
        if legacy is None or legacy.get("kind") != "external-user":
            continue
        filename = legacy.get("uwi_filename")
        target = queue.by_name.get(filename) if isinstance(filename, str) else None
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
                and any(not _dependency_targets(entry, dependency, queue.grouped) for dependency in graph[entry.filename])
            }
        )
    )
    cyclic = tuple(sorted((queue.cycles.intersection(dependency_map)) - deferred))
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
    release_waits: set[str] = set()
    rework_waits: set[str] = set()
    published = _ReleaseWaits(branch_settings, resolver_cache)
    replies = queue.replies
    internal_wait_targets: dict[tuple[str, str | None], tuple[QueueEntry, ...]] = {}
    unconfirmed_wait_targets: dict[tuple[str, str | None], tuple[QueueEntry, ...]] = {}
    for entry in active:
        if entry.filename in deferred:
            blocked.append(entry.filename)
            continue
        if rework.kept_for_another_place((parse_frontmatter(entry.text) or ({}, ""))[0], now_utc):
            blocked.append(entry.filename)
            rework_waits.add(entry.filename)
            continue
        if entry.filename in permanently_blocked or (entry.kind == WI_TYPE_UWI and entry.uwi_answered is False):
            blocked.append(entry.filename)
            continue
        waiting_targets = tuple(
            target
            for dependency in graph.get(entry.filename, ())
            for target in _dependency_targets(entry, dependency, queue.grouped)
            if (target.filename, target.target_repo) in queue.unfinished
            and target.filename not in (landing_together or {}).get(entry.filename, ())
        )
        legacy_satisfied = _legacy_dependency_is_satisfied(
            entry,
            all_active=all_active,
            terminal=queue.terminal,
            target_active=active,
            now=now_utc,
            resolver_cache=resolver_cache,
        )
        if _has_explicit_dependencies(entry):
            waiting = bool(waiting_targets)
        else:
            waiting = legacy_satisfied is False or any(
                (target.filename, target.target_repo) in queue.held
                or not (target.kind == WI_TYPE_UWI and target.uwi_answered is True)
                for target in waiting_targets
            )
        # 返事が決まる前に作業を始めさせない。取り込みを待つだけの変更は、返事を待たせる理由がない。
        # pyfltr: allow-comment(判断の理由)
        if (
            entry.filename in replies
            and entry.in_inbox
            and not has_merge_branch((parse_frontmatter(entry.text) or ({}, ""))[0])
        ):
            replying = tuple(target for target in all_active if target.filename in replies[entry.filename])
            waiting_targets = tuple(dict.fromkeys((*waiting_targets, *replying)))
            waiting = True
        key = (entry.filename, entry.target_repo)
        unconfirmed = entry.filename in unconfirmed_branches
        observed = (parse_frontmatter(entry.text) or ({}, ""))[0].get(WI_OBSERVES_KEY)
        if not waiting and isinstance(observed, str) and published.awaits_release(entry, queue.by_name.get(observed), now_utc):
            blocked.append(entry.filename)
            release_waits.add(entry.filename)
            continue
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
    eligible = ready | internal_waits
    inbox = {(entry.filename, entry.target_repo) for entry in active if entry.in_inbox}
    return ReadinessResult(
        ready=tuple(sorted({name for name, _repo in ready})),
        blocked=tuple(sorted(blocked)),
        internal_dependency_waits=tuple(sorted(name for name, _repo in internal_waits)),
        frontmatter_broken=broken,
        invalid_dependencies=invalid,
        missing_dependencies=missing_dependencies,
        self_dependencies=self_dependencies,
        cyclic_dependencies=cyclic,
        cooldown_pending=tuple(sorted(cooldown_pending)),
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
        release_waits=frozenset(release_waits),
        rework_waits=frozenset(rework_waits),
        internal_prerequisites=tuple(
            sorted(
                (name, tuple(dict.fromkeys(target.filename for target in targets)))
                for (name, repo), targets in internal_wait_targets.items()
                if (name, repo) in internal_waits
            )
        ),
        startable_together=frozenset(name for name, _repo in _startable_together(internal_waits, internal_wait_targets, inbox)),
    )
