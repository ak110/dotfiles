"""`atk wi`の状態遷移コマンドが`--all`指定時に行う候補選定・確認・確認後の一致判定を提供する。

候補の選定、一覧表示、確認および確認済み記録との一致判定は操作によらず共通である。
操作ごとに変わるのは遷移元状態集合、メッセージの操作名、および確定した候補へ適用する処理だけとする。
適用処理は呼び出し側が`apply_fn`で渡す。状態遷移の適用は`mutations/transitions.py`が持つため、
本モジュールからそのモジュールをimportすると循環参照になるためである。
"""

import pathlib
import sys
import typing
from collections.abc import Callable, Iterable

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import attachments
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import processing_owner as _processing_owner
from agent_toolkit._atk.wi import readiness as _wi_readiness
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.constants import BULK_ACTION_LABELS, WI_STATE_PROCESSING, WI_TYPES, bulk_source_states
from agent_toolkit._atk.wi.listing import print_entries
from agent_toolkit._atk.wi.repo import resolve_repo_id


class CandidateKey(typing.NamedTuple):
    state: str
    name: str
    target_repo: str
    text: str
    entry_type: str


type CandidateSnapshot = tuple[CandidateKey, ...]
type ApplyCandidates = Callable[[pathlib.Path, list[_wi_entries.EntryRecord]], list[str]]


def _select_candidates(
    private_notes: pathlib.Path,
    target_repo: Iterable[str],
    *,
    status: Iterable[str],
    entry_type: Iterable[str],
    answered: Iterable[str],
    source: Iterable[str] | None,
    source_states: tuple[str, ...],
) -> list[_wi_entries.EntryRecord]:
    return [
        entry
        for entry in _wi_entries.select_entries(
            private_notes,
            status=status,
            target_repo=target_repo,
            entry_type=entry_type,
            answered=answered,
            source=source,
        )
        if entry[3] in source_states and entry[4] in WI_TYPES
    ]


def _candidate_key(entry: _wi_entries.EntryRecord) -> CandidateKey:
    path, target_repo, text, state, entry_type = entry
    assert entry_type is not None
    return CandidateKey(state, path.name, target_repo, text, entry_type)


def _snapshot(candidates: list[_wi_entries.EntryRecord]) -> CandidateSnapshot:
    return tuple(_candidate_key(entry) for entry in candidates)


def _ensure_processing_is_explicit(
    candidates: list[_wi_entries.EntryRecord],
    *,
    force: bool,
) -> None:
    protected = [path.name for path, _repo, _text, state, _type in candidates if state == WI_STATE_PROCESSING]
    if protected and not force:
        _outcome.report_failure(
            f"processing状態のファイルは、--forceを指定しない限り削除できない: {', '.join(protected)}",
            next_action="削除するには--forceを指定する",
        )
        sys.exit(2)


def _confirm(count: int, label: str) -> bool:
    if not sys.stdin.isatty():
        _outcome.report_failure(
            f"非対話環境では一括{label}の確認を受け取れない", next_action=f"非対話環境で一括{label}するには--yesを指定する"
        )
        sys.exit(2)
    answer = input(f"上記{count}件を{label}します。続行しますか？ [Y/n]: ")
    return answer.strip().casefold() in {"", "y", "yes"}


def _remove_candidates(
    private_notes: pathlib.Path,
    candidates: list[_wi_entries.EntryRecord],
    *,
    note: str | None,
) -> list[str]:
    """ロック保持下で候補を削除し、単一commit・pushへまとめる。"""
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


def _apply_confirmed_candidates(
    private_notes: pathlib.Path,
    normalized_repos: tuple[str, ...],
    candidates: list[_wi_entries.EntryRecord],
    *,
    action: str,
    status: Iterable[str],
    entry_type: Iterable[str],
    answered: Iterable[str],
    source: Iterable[str] | None,
    actor_is_agent: bool,
    apply_fn: ApplyCandidates,
    before_owner_update: Callable[[list[_wi_entries.EntryRecord]], None] | None,
) -> list[str]:
    """remote同期後の候補を確認済み記録と突合し、内容が変わらない項目だけへ適用する。

    同期後に新規出現した項目は確認を経ていないため対象にしない。
    確認済みでも状態移動・本文変更・消失で記録と一致しなくなった項目は対象から外し、標準出力へ報告する。
    """
    label = BULK_ACTION_LABELS[action]
    source_states = bulk_source_states(action, actor_is_agent=actor_is_agent)
    confirmed = _snapshot(candidates)
    confirmed_keys = set(confirmed)
    with _wi_sync.repo_lock(private_notes):
        if actor_is_agent and action in _processing_owner.EXIT_ACTIONS:
            if before_owner_update is not None and _wi_sync.has_remote(private_notes):
                _wi_sync.synchronize_owner_check(private_notes, before_update=lambda: before_owner_update(candidates))
            else:
                _wi_sync.synchronize_owner_check(private_notes)
        else:
            _wi_sync.pull(private_notes)
        current = _select_candidates(
            private_notes,
            normalized_repos,
            status=status,
            entry_type=entry_type,
            answered=answered,
            source=source,
            source_states=source_states,
        )
        current_keys = {_candidate_key(entry) for entry in current}
        applicable = [entry for entry in current if _candidate_key(entry) in confirmed_keys]
        changed = [key.name for key in confirmed if key not in current_keys]
        if changed:
            _outcome.report_warning(
                f"確認後に変更されたため{label}しない: {', '.join(changed)}",
                next_action=(
                    f"変更された項目を`atk wi show <ファイル名>`で確認し、{label}する場合は同じコマンドを再実行してください"
                ),
                to_stderr=False,
            )
        if not applicable:
            _outcome.report_success(f"対象0件のため{label}しなかった（変更は無い）: {', '.join(normalized_repos)}")
            return []
        return apply_fn(private_notes, applicable)


def bulk_apply_entries(
    private_notes: pathlib.Path,
    *,
    action: str,
    target_repo: Iterable[str],
    assume_yes: bool,
    force: bool,
    skip_pull: bool,
    status: Iterable[str],
    entry_type: Iterable[str],
    answered: Iterable[str],
    source: Iterable[str] | None,
    actor_is_agent: bool,
    apply_fn: ApplyCandidates,
    before_owner_update: Callable[[list[_wi_entries.EntryRecord]], None] | None = None,
) -> list[str]:
    """対象リポジトリの候補を一覧表示し、確認後に一括でその操作を適用する。

    `skip_pull`が真の場合は候補選定・一覧表示・確認をローカル状態で行う。
    適用の直前は`skip_pull`によらずremote同期し、確認済みで内容が変わらない項目だけへ適用する。
    """
    label = BULK_ACTION_LABELS[action]
    source_states = bulk_source_states(action, actor_is_agent=actor_is_agent)
    normalized_repos = tuple(dict.fromkeys(resolve_repo_id(repo) for repo in target_repo))
    with _wi_sync.repo_lock(private_notes):
        if not skip_pull:
            _wi_sync.pull(private_notes)
        candidates = _select_candidates(
            private_notes,
            normalized_repos,
            status=status,
            entry_type=entry_type,
            answered=answered,
            source=source,
            source_states=source_states,
        )
        readiness = _wi_readiness.calculate_readiness(
            private_notes, normalized_repos[0] if len(normalized_repos) == 1 else None
        )

    if not assume_yes:
        print_entries(candidates, readiness)
    if not candidates:
        _outcome.report_success(f"対象0件のため{label}しなかった（変更は無い）: {', '.join(normalized_repos)}")
        return []
    if action == "remove":
        _ensure_processing_is_explicit(candidates, force=force)
    if not assume_yes and not _confirm(len(candidates), label):
        _outcome.report_success(f"確認で中止したため{label}しなかった（変更は無い）")
        return []
    return _apply_confirmed_candidates(
        private_notes,
        normalized_repos,
        candidates,
        action=action,
        status=status,
        entry_type=entry_type,
        answered=answered,
        source=source,
        actor_is_agent=actor_is_agent,
        apply_fn=apply_fn,
        before_owner_update=before_owner_update,
    )


def remove_all_entries(
    private_notes: pathlib.Path,
    *,
    target_repo: Iterable[str],
    assume_yes: bool,
    force: bool,
    note: str | None,
    skip_pull: bool,
    status: Iterable[str],
    entry_type: Iterable[str],
    answered: Iterable[str],
    source: Iterable[str] | None,
    actor_is_agent: bool,
) -> list[str]:

    def apply_fn(notes: pathlib.Path, candidates: list[_wi_entries.EntryRecord]) -> list[str]:
        return _remove_candidates(notes, candidates, note=note)

    return bulk_apply_entries(
        private_notes,
        action="remove",
        target_repo=target_repo,
        assume_yes=assume_yes,
        force=force,
        skip_pull=skip_pull,
        status=status,
        entry_type=entry_type,
        answered=answered,
        source=source,
        actor_is_agent=actor_is_agent,
        apply_fn=apply_fn,
    )
