from __future__ import annotations

import pathlib
import typing
from collections.abc import Callable

from agent_toolkit._atk.wi import attachments
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import sync as _wi_sync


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


def _pull_candidates(private_notes: pathlib.Path) -> None:
    # 確認対象の取得は、変更の確定後に裏で送信するかどうかとは別に同期する。  # pyfltr: allow-comment
    with _wi_sync.local_save(False):
        _wi_sync.pull(private_notes)


def read_candidates[T](private_notes: pathlib.Path, *, skip_pull: bool, read: Callable[[], T]) -> T:
    with _wi_sync.repo_lock(private_notes):
        if not skip_pull:
            _pull_candidates(private_notes)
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
    with _wi_sync.repo_lock(private_notes):
        _wi_sync.ensure_mutation_allowed(private_notes)
        _pull_candidates(private_notes)
        current = select()
        current_keys = {_candidate_key(entry) for entry in current}
        applicable = [entry for entry in current if _candidate_key(entry) in confirmed_keys]
        changed = [key.name for key in confirmed if key not in current_keys]
        if changed:
            report_changed(changed)
        return apply_fn(private_notes, applicable) if applicable else []


def remove_candidates(
    private_notes: pathlib.Path,
    candidates: list[_wi_entries.EntryRecord],
    *,
    note: str | None,
) -> list[str]:
    removed = [path for path, *_ in candidates]
    removed.extend(attachments.paths_for_removal(private_notes, removed))
    for path in removed:
        path.unlink()
    count = len(candidates)
    item_word = "entry" if count == 1 else "entries"
    note_suffix = f" (理由: {note})" if note else ""
    _wi_sync.commit_and_push(
        private_notes,
        f"chore: remove {count} {item_word}{note_suffix}",
        [str(path.relative_to(private_notes)) for path in removed],
    )
    return [path.name for path, _repo, _text, _state, _type in candidates]
