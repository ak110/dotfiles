from __future__ import annotations

import dataclasses
import datetime
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

from agent_toolkit._atk.wi import effect_check, entries, frontmatter
from effect_candidate_classification import Change
from effect_release_evidence import HISTORY_ERRORS, History, history_diagnostic


@dataclasses.dataclass(frozen=True)
class QueueItem:
    name: str
    repository: str
    time: datetime.datetime | None
    reason: str
    changes: tuple[Change, ...]
    detail: str | None = None


def _time(text: str) -> datetime.datetime | None:
    values = effect_check.result_values(text, "処理日時")
    if not values:
        return None
    try:
        value = datetime.datetime.fromisoformat(values[-1])
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.astimezone()


def _delivered(path: str) -> bool:
    """配布先で読まれない試験と開発記録の変更を、稼働の判定から外す。pyfltr: allow-comment"""
    name = path.rsplit("/", 1)[-1]
    return not (
        path.startswith("docs/development/")
        or name == "conftest.py"
        or name.endswith("_test.py")
        or (name.startswith("test_") and name.endswith(".py"))
    )


def _package(path: str, *, marketplace: bool, tagged_package: str) -> str:
    first, _, _ = path.partition("/")
    if marketplace and first in {"agent-toolkit", "agent-basics"}:
        return first
    return tagged_package


def _changes(history: History, text: str, *, marketplace: bool, tagged_package: str) -> tuple[Change, ...] | str:
    revisions = effect_check.result_values(text, "対応commit")
    if not revisions:
        return ()
    commits: dict[str, set[str]] = {}
    paths: dict[str, set[str]] = {}
    for revision in revisions:
        if (commit := history.resolve(revision)) is None:
            return "対応commitを宛先の履歴で解決できない"
        for path in filter(_delivered, history.files.get(commit, ())):
            package = _package(path, marketplace=marketplace, tagged_package=tagged_package)
            commits.setdefault(package, set()).add(commit)
            paths.setdefault(package, set()).add(path)
    if not commits:
        return "配布物を変えない変更（試験・開発記録のみ）"
    return tuple(Change(package, frozenset(values), frozenset(paths[package])) for package, values in commits.items())


def pending_entries(private_notes: Path) -> Iterator[tuple[Path, str, str]]:
    for path, repo, text, _state, _kind in entries.iter_entries(private_notes, ("adopted",), None, "awi"):
        parsed = frontmatter.parse_frontmatter(text)
        if parsed is not None and parsed[0].get("effect_check") == "pending":
            yield path, repo, text


def pending(
    selected: tuple[tuple[Path, str, str], ...],
    histories: dict[str, History],
    plugin_repositories: frozenset[str],
    tag_repositories: frozenset[str],
    failures: dict[str, str],
) -> Iterator[QueueItem]:
    revisions: dict[str, set[str]] = defaultdict(set)
    for _, repo, text in selected:
        revisions[repo].update(effect_check.result_values(text, "対応commit"))
    for repo, values in revisions.items():
        if (history := histories.get(repo)) is not None:
            try:
                history.prepare(values)
            except HISTORY_ERRORS as error:
                failures[repo] = history_diagnostic(history.path, error)
    for path, repo, text in selected:
        time, reason = _time(text), effect_check.pending_reason(text) or "実利用での効果を未確認"
        if (history := histories.get(repo)) is None or repo in failures:
            yield QueueItem(path.name, repo, time, reason, (), failures.get(repo, "宛先の作業ツリーの場所が不明"))
            continue
        try:
            changes = _changes(
                history,
                text,
                marketplace=repo in plugin_repositories,
                tagged_package=f"repo:{repo}" if repo in tag_repositories else "",
            )
        except HISTORY_ERRORS as error:
            yield QueueItem(path.name, repo, time, reason, (), history_diagnostic(history.path, error))
            continue
        if isinstance(changes, str):
            yield QueueItem(path.name, repo, time, reason, (), changes)
            continue
        yield QueueItem(path.name, repo, time, reason, changes)
