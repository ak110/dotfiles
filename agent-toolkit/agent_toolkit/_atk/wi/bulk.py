import pathlib
import sys
from collections.abc import Iterable

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import bulk_sync
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import readiness as _wi_readiness
from agent_toolkit._atk.wi.constants import BULK_ACTION_LABELS, WI_STATE_PROCESSING, WI_TYPES, bulk_source_states
from agent_toolkit._atk.wi.listing import print_entries
from agent_toolkit._atk.wi.repo import resolve_repo_id
from agent_toolkit._common.rejection import Check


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
            check=Check.MISTAKE,
        )
        sys.exit(2)


def _confirm(count: int, label: str) -> bool:
    if not sys.stdin.isatty():
        _outcome.report_failure(
            f"非対話環境では一括{label}の確認を受け取れない",
            next_action=f"非対話環境で一括{label}するには--yesを指定する",
            check=Check.MISTAKE,
        )
        sys.exit(2)
    answer = input(f"上記{count}件を{label}します。続行しますか？ [Y/n]: ")
    return answer.strip().casefold() in {"", "y", "yes"}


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
    apply_fn: bulk_sync.ApplyCandidates,
    user_instruction: bool = False,
) -> list[str]:
    """対象リポジトリの候補を一覧表示し、確認後に一括でその操作を適用する。  pyfltr: allow-comment

    `skip_pull`が真の場合は候補選定・一覧表示・確認をローカル状態で行う。
    適用の直前は`skip_pull`によらずremote同期し、確認済みで内容が変わらない項目だけへ適用する。
    """
    label = BULK_ACTION_LABELS[action]
    source_states = bulk_source_states(action, actor_is_agent=actor_is_agent, user_instruction=user_instruction)
    normalized_repos = tuple(dict.fromkeys(resolve_repo_id(repo) for repo in target_repo))

    def select() -> list[_wi_entries.EntryRecord]:
        return _select_candidates(
            private_notes,
            normalized_repos,
            status=status,
            entry_type=entry_type,
            answered=answered,
            source=source,
            source_states=source_states,
        )

    def read() -> tuple[list[_wi_entries.EntryRecord], _wi_readiness.ReadinessResult]:
        return select(), _wi_readiness.calculate_readiness(
            private_notes, normalized_repos[0] if len(normalized_repos) == 1 else None
        )

    candidates, readiness = bulk_sync.read_candidates(private_notes, skip_pull=skip_pull, read=read)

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

    def report_changed(changed: list[str]) -> None:
        _outcome.report_warning(
            f"確認後に変更されたため{label}しない: {', '.join(changed)}",
            next_action=(
                f"変更された項目を`atk wi show <ファイル名>`で確認し、{label}する場合は同じコマンドを再実行してください"
            ),
            to_stderr=False,
        )

    applied = bulk_sync.apply_confirmed_candidates(
        private_notes, candidates, select=select, report_changed=report_changed, apply_fn=apply_fn
    )
    if not applied:
        _outcome.report_success(f"対象0件のため{label}しなかった（変更は無い）: {', '.join(normalized_repos)}")
    return applied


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
        return bulk_sync.remove_candidates(notes, candidates, note=note)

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
