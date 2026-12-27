from __future__ import annotations

import pathlib
import typing
from collections.abc import Callable

from agent_toolkit._atk import git_sync, wi_save
from agent_toolkit._atk.wi import attachments, restore
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._common import wi_archive


class CandidateKey(typing.NamedTuple):
    state: str
    name: str
    target_repo: str
    text: str
    entry_type: str


type CandidateSnapshot = tuple[CandidateKey, ...]
type ApplyCandidates = Callable[[pathlib.Path, list[_wi_entries.EntryRecord]], list[str]]


def _candidate_key(entry: _wi_entries.EntryRecord) -> CandidateKey:
    path, target_repo, text, state, entry_type = entry
    assert entry_type is not None
    return CandidateKey(state, path.name, target_repo, text, entry_type)


def _snapshot(candidates: list[_wi_entries.EntryRecord]) -> CandidateSnapshot:
    return tuple(_candidate_key(entry) for entry in candidates)


def read_candidates[T](private_notes: pathlib.Path, *, skip_pull: bool, read: Callable[[], T]) -> T:
    with _wi_sync.repo_lock(private_notes):
        if not skip_pull:
            _wi_sync.pull_remote(private_notes, progress="一括操作の候補を取得するため同期中")
        return read()


def apply_confirmed_candidates(
    private_notes: pathlib.Path,
    candidates: list[_wi_entries.EntryRecord],
    *,
    select: Callable[[], list[_wi_entries.EntryRecord]],
    report_changed: Callable[[list[str]], None],
    apply_fn: ApplyCandidates,
) -> list[str]:
    confirmed = _snapshot(candidates)
    confirmed_keys = set(confirmed)
    reported: set[str] = set()

    def apply() -> list[str]:
        with _wi_sync.repo_lock(private_notes):
            _wi_sync.ensure_mutation_allowed(private_notes)
            restore.save_interrupted(private_notes)
            _wi_sync.pull_remote(private_notes, progress="一括操作の対象を再確認するため同期中")
            current = select()
            current_keys = {_candidate_key(entry) for entry in current}
            applicable = [entry for entry in current if _candidate_key(entry) in confirmed_keys]
            changed = [key.name for key in confirmed if key not in current_keys and key.name not in reported]
            if changed:
                report_changed(changed)
                reported.update(changed)
            return apply_fn(private_notes, applicable) if applicable else []

    return git_sync.retry_claim(apply)


def remove_candidates(
    private_notes: pathlib.Path,
    candidates: list[_wi_entries.EntryRecord],
    *,
    note: str | None,
) -> list[str]:
    removed = [path for path, *_ in candidates]
    restoration = restore.Restoration(private_notes, wi_archive.records(private_notes, (path.name for path in removed)))
    removed.extend(attachments.paths_for_removal(private_notes, removed))
    for path in removed:
        if path not in restoration.paths:
            wi_save.remove(path)
    count = len(candidates)
    item_word = "entry" if count == 1 else "entries"
    note_suffix = f" (理由: {note})" if note else ""
    _wi_sync.commit_and_push(
        private_notes,
        f"chore: remove {count} {item_word}{note_suffix}",
        restoration.changes(removed),
    )
    return [path.name for path, _repo, _text, _state, _type in candidates]
