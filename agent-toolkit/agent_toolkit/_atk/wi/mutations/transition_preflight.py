from __future__ import annotations

import pathlib
import subprocess
import sys
import typing
from collections.abc import Callable, Set

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.git_sync_diagnostics import GitSyncError, _recovery_command
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import legacy as _legacy
from agent_toolkit._atk.wi import processing_owner as _owner
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.constants import (
    BULK_SOURCE_STATES,
    TRANSITION_EXPLICIT_STATES,
    WI_AGENT_REMOVABLE_STATES,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATES,
    WI_TYPE_AWI,
    WI_USER_REMOVABLE_STATES,
)
from agent_toolkit._atk.wi.mutations.targets import (
    entry_target_repo,
)
from agent_toolkit._atk.wi.repo import (
    resolve_repo_id,
    verify_target_repo_content,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as _git

_AGENT_REMOVE_NEXT_ACTION = "削除はユーザーへ依頼する。不要になった項目なら`atk wi reject`で不採用にする"

_AGENT_PROCESSING_HOLD_NEXT_ACTION = (
    "別セッションが処理中の要求を改訂する場合は保留せず、`agent-toolkit:atk-mode/references/states-and-dependencies.md`「状態と依存」の処理中の項目の扱いに従い、"
    "書き換えたい内容を新しい項目として投入するか`atk wi edit --append`で追記する。"
    "自セッションの作業`process-wi`（`/atk-mode process-wi`）が処理中の項目を回答待ちなどで保留する場合は"
    "`--state=processing`を付けて再実行する"
)

_IMPLICIT_TERMINAL_STATE_PRIORITY = (WI_STATE_PROCESSING, WI_STATE_INBOX, WI_STATE_HOLD)


def _implicit_terminal_source_states(action: str) -> tuple[str, ...]:
    return tuple(
        sorted(
            BULK_SOURCE_STATES[action],
            key=lambda state: (
                _IMPLICIT_TERMINAL_STATE_PRIORITY.index(state)
                if state in _IMPLICIT_TERMINAL_STATE_PRIORITY
                else len(_IMPLICIT_TERMINAL_STATE_PRIORITY)
            ),
        )
    )


def validate_transition_options(
    action: str,
    filenames: list[str],
    *,
    state: str | None,
    expected_content: str | None,
    cooldown_days: int | None,
) -> None:
    if action not in {"start-processing", "return-to-inbox", "hold", "unhold", "adopt", "reject", "remove"}:
        raise WebInputError(
            f"未知のエントリ操作です: {action}",
            next_action="start-processing・return-to-inbox・hold・unhold・adopt・reject・removeのいずれかを指定する",
        )
    if cooldown_days is not None and (action != "return-to-inbox" or cooldown_days < 3):
        raise WebInputError(
            "cooldown_daysはreturn-to-inboxで3以上を指定してください",
            next_action="return-to-inboxで3以上の日数を指定するか、cooldown_daysの指定を外して再実行する",
        )
    accepted_states = TRANSITION_EXPLICIT_STATES.get(action, ())
    state_is_valid = state in accepted_states
    if state is not None and not state_is_valid:
        rendered_states = "、".join(accepted_states) if accepted_states else "なし"
        raise WebInputError(
            f"操作{action}はstate={state}を受理しません。明示stateとして受理する状態: {rendered_states}",
            next_action=(
                f"stateの指定を外すか、{rendered_states}のいずれかを指定して再実行する"
                if accepted_states
                else "stateの指定を外して再実行する"
            ),
        )
    if expected_content is not None and (action != "remove" or len(filenames) != 1):
        raise WebInputError(
            "expected_contentはremoveで1件を指定する場合に限り使用できます",
            next_action="expected_contentの指定を外すか、removeで対象を1件だけ指定して再実行する",
        )


def resolve_transition_paths(
    private_notes: pathlib.Path,
    action: str,
    filenames: list[str],
    state: str | None,
    *,
    missing_is_conflict: bool,
    actor_is_agent: bool,
) -> list[pathlib.Path]:
    removable_states = WI_AGENT_REMOVABLE_STATES if actor_is_agent else WI_USER_REMOVABLE_STATES
    if action == "remove" and state is not None and state not in removable_states:
        raise WebInputError(f"エージェント環境ではstate={state}の項目を削除できません", next_action=_AGENT_REMOVE_NEXT_ACTION)
    try:
        records, missing = _wi_entries.read_named_entries(
            private_notes, _wi_entries.validate_named_filenames(private_notes, filenames), target_repo=None
        )
    except (OSError, UnicodeError) as error:
        if missing_is_conflict:
            raise RuntimeError("編集中に他プロセスが対象を変更しました") from error
        raise
    return _select_transition_paths(
        action,
        state,
        [(path, actual_state) for path, _, _, actual_state, _ in records],
        missing,
        missing_is_conflict=missing_is_conflict,
        actor_is_agent=actor_is_agent,
    )


def _select_transition_paths(
    action: str,
    state: str | None,
    candidates: list[tuple[pathlib.Path, str]],
    missing: list[str],
    *,
    missing_is_conflict: bool,
    actor_is_agent: bool,
) -> list[pathlib.Path]:
    removable_states = WI_AGENT_REMOVABLE_STATES if actor_is_agent else WI_USER_REMOVABLE_STATES
    for path, actual_state in candidates:
        if action == "remove" and actual_state not in removable_states:
            raise WebInputError(
                f"エージェント環境ではstate={actual_state}の項目を削除できません", next_action=_AGENT_REMOVE_NEXT_ACTION
            )
        if action == "hold" and state is None and actor_is_agent and actual_state == WI_STATE_PROCESSING:
            raise WebInputError(
                f"エージェント環境では処理中（processing）の項目を--state=processingの指定なしに保留できません: {path.name}",
                next_action=_AGENT_PROCESSING_HOLD_NEXT_ACTION,
            )
    accepted = (
        (state,)
        if state is not None
        else {
            "start-processing": (WI_STATE_INBOX,),
            "return-to-inbox": (WI_STATE_PROCESSING,),
            "unhold": (WI_STATE_HOLD,),
            "hold": (WI_STATE_INBOX, WI_STATE_PROCESSING),
            "adopt": _implicit_terminal_source_states("adopt"),
            "reject": _implicit_terminal_source_states("reject"),
            "remove": removable_states,
        }[action]
    )
    missing = [*missing, *(path.name for path, actual in candidates if actual not in accepted)]
    if missing:
        if missing_is_conflict:
            raise RuntimeError("編集中に他プロセスが対象を変更しました")
        _outcome.report_failure(
            f"{'・'.join(accepted)}に存在しない: {', '.join(missing)}",
            next_action="`atk wi list --state=all`でファイル名と保存状態を確認して再実行する",
        )
        sys.exit(2)
    return [path for path, _ in candidates]


def validate_transition_targets(
    paths: list[pathlib.Path],
    *,
    action: str,
    target_repo: str | typing.Iterable[str] | None,
    expected_content: str | None,
    cooldown_days: int | None,
    force: bool,
) -> str | None:
    current_content: str | None = None
    if action == "remove" and expected_content is not None:
        try:
            current_content = paths[0].read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise RuntimeError("編集中に他プロセスが対象を変更しました") from error
        if current_content != expected_content:
            raise RuntimeError("編集中に他プロセスが対象を変更しました")
    raw_target_repos = (target_repo,) if isinstance(target_repo, str) else tuple(target_repo or ())
    normalized_target_repos = tuple(dict.fromkeys(resolve_repo_id(repo) for repo in raw_target_repos))
    for path in paths:
        content = current_content if current_content is not None else path.read_text(encoding="utf-8")
        if action == "start-processing":
            _wi_entries.entry_type_of(path, content)

            entry_target_repo(path, content)
        if len(normalized_target_repos) <= 1:
            verify_target_repo_content(path, content, normalized_target_repos[0] if normalized_target_repos else None)
        else:
            actual_target_repo = entry_target_repo(path, content)
            if actual_target_repo not in normalized_target_repos:
                _outcome.report_failure(
                    f"target_repoが一致しない: 期待={', '.join(normalized_target_repos)} 実際={actual_target_repo} "
                    f"ファイル={path}",
                    next_action=(
                        f"実際の値を--target-repoへ指定し直すか、`atk wi show {path.name}`で別リポジトリの項目でないか確認する"
                    ),
                )
                sys.exit(2)
    if cooldown_days is not None:
        non_awi = [
            path.name for path in paths if _wi_entries.entry_type_of(path, path.read_text(encoding="utf-8")) != WI_TYPE_AWI
        ]
        if non_awi:
            raise WebInputError(
                f"`--cooldown-days`はAWI専用です: {', '.join(non_awi)}",
                next_action="--cooldown-daysの対象からAWI以外の項目を外して再実行する",
            )
    if action == "remove" and not force:
        protected = [path.name for path in paths if _wi_entries.entry_state_of(path) == WI_STATE_PROCESSING]
        if protected:
            _outcome.report_failure(
                f"processing状態のファイルは、--forceを指定しない限り削除できない: {', '.join(protected)}",
                next_action="削除するには--force（Web APIはforce指定）を指定する",
            )
            sys.exit(2)
    return current_content


def verify_exit_owner(
    private_notes: pathlib.Path,
    paths: list[pathlib.Path],
    *,
    skip_push: bool,
    previous: dict[pathlib.Path, _owner.Owner] | None = None,
) -> dict[pathlib.Path, _owner.Owner]:
    current = _owner.snapshot(paths)
    missing = (previous or {}).keys() - current.keys()
    if missing:
        raise WebInputError(
            "取得後にprocessingの担当が無くなりました: " + "、".join(sorted(path.name for path in missing)),
            next_action="`atk wi show --pull`で対象の現在の状態を確認する",
        )
    if not current:
        return {}
    has_upstream = _wi_sync.has_remote(private_notes)
    _verify_exit_actor(current, skip_push=skip_push and has_upstream)
    try:
        _wi_sync.ensure_guarded_update_clean(private_notes)
    except GitSyncError as error:
        raise _dirty_exit_error(private_notes, error) from error
    if has_upstream:
        _owner.verify_upstream(private_notes, current)
    return current


def _verify_exit_actor(owners: dict[pathlib.Path, _owner.Owner], *, skip_push: bool) -> None:
    if skip_push:
        _outcome.report_warning(
            "担当付きの項目の終了は担当の照合のため送信する。--skip-pushは送信を省かない",
            next_action="担当付きの項目の終了では--skip-pushを外してよい",
        )
    _owner.verify_actor(owners, _owner.current())


def _dirty_exit_error(private_notes: pathlib.Path, error: GitSyncError) -> WebInputError:
    status = _recovery_command(private_notes.absolute(), "status")
    return WebInputError(
        error.reason,
        next_action=f"{status}で未保存の変更を確認し、保存してから同じ操作を実行する",
    )


def _git_predicate(private_notes: pathlib.Path, args: list[str]) -> bool:
    result = _git.run(args, private_notes, check=False, capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
    return result.returncode == 0


def _guard_dirty_exit(
    notes: pathlib.Path,
    owner_candidates: Callable[[set[pathlib.Path]], dict[pathlib.Path, _owner.Owner]],
    *,
    skip_push: bool,
    prior_paths: Set[pathlib.Path] = frozenset(),
    validate_pending: Callable[[set[pathlib.Path]], None] | None = None,
) -> None:
    try:
        _wi_sync.ensure_guarded_update_clean(notes)
    except GitSyncError as error:
        if _git_predicate(notes, ["merge-base", "--is-ancestor", "@{u}", "HEAD"]):
            incoming: set[pathlib.Path] = set()
        elif _git_predicate(notes, ["merge-base", "--is-ancestor", "HEAD", "@{u}"]):
            result = _git.run(
                ["diff", "--name-only", "--no-renames", "-z", "HEAD", "@{u}"],
                notes,
                check=True,
                capture_output=True,
                text=True,
            )
            incoming = {notes / path for path in result.stdout.split("\0") if path}
        elif _git_predicate(notes, ["diff", "--quiet", "HEAD", "@{u}"]):
            incoming = set()
        else:
            return
        owners = owner_candidates(incoming)
        if not owners:
            return
        if incoming:
            # 先に分かるcheckoutの衝突は、未保存変更だけを理由とする拒否と区別する。  # pyfltr: allow-comment
            _wi_sync.run_git(["read-tree", "-n", "-m", "-u", "HEAD", "@{u}"], notes)
        if validate_pending is not None:
            validate_pending(incoming)
        # 取得済みの本文から判定した担当は照合済み。ローカルから採った担当だけ照合する。  # pyfltr: allow-comment
        _owner.verify_upstream(
            notes, {path: owner for path, owner in owners.items() if path in prior_paths or path not in incoming}
        )
        _verify_exit_actor(owners, skip_push=skip_push)
        raise _dirty_exit_error(notes, error) from error


def _named_incoming_paths(notes: pathlib.Path, names: set[str], incoming: set[pathlib.Path]) -> set[pathlib.Path]:
    matched = set()
    for path in incoming:
        if path.name not in names:
            continue
        parts = path.relative_to(notes).parts
        is_dated = len(parts) == 3 and len(parts[0]) == 4 and len(parts[1]) == 2 and all(p.isdigit() for p in parts[:2])
        if is_dated or _legacy.legacy_entry_layout(path.relative_to(notes)) is not None:
            matched.add(path)
    return matched


def _named_exit_owners(
    notes: pathlib.Path,
    names: set[str],
    local_paths: set[pathlib.Path],
    prior: dict[pathlib.Path, _owner.Owner],
    incoming: set[pathlib.Path],
) -> dict[pathlib.Path, _owner.Owner]:
    owners = prior.copy()
    local_paths.update(_named_incoming_paths(notes, names, incoming))
    for path in sorted(local_paths - owners.keys()):
        text = _upstream_entry_text(notes, path)
        if path in incoming:
            text = _project_legacy_text(notes, path, text)
        if text is not None and (owner := _owner.from_text(text)) is not None:
            owners[path] = owner
    return owners


def _upstream_entry_text(notes: pathlib.Path, path: pathlib.Path) -> str | None:
    result = _git.run(
        ["show", f"@{{u}}:{path.relative_to(notes).as_posix()}"], notes, check=False, capture_output=True, text=True
    )
    return result.stdout if result.returncode == 0 else None


def _project_legacy_text(notes: pathlib.Path, path: pathlib.Path, text: str | None) -> str | None:
    layout = _legacy.legacy_entry_layout(path.relative_to(notes))
    return _legacy.migrate_legacy_entry_text(text, layout) if text is not None and layout is not None else text


def _project_named_transition_inputs(
    notes: pathlib.Path,
    names: list[tuple[str, str]],
    records: list[_wi_entries.EntryRecord],
    incoming: set[pathlib.Path],
) -> tuple[list[tuple[pathlib.Path, str]], list[str]]:
    matched = _named_incoming_paths(notes, {name for _, name in names}, incoming)
    affected = {path.name for path in matched}
    effective = {path.name: (path, state) for path, _, _, state, _ in records if path.name not in affected}
    if affected:
        sources = matched | {path for path in _wi_entries.iter_entry_paths(notes) if path.name in affected}
        for path in sorted(
            sources, key=lambda path: (WI_STATES.index(path.parent.name) + 1 if path.parent.name in WI_STATES else 0, path)
        ):
            if path.name in effective:
                continue
            text = _upstream_entry_text(notes, path) if path in incoming else path.read_text(encoding="utf-8")
            text = _project_legacy_text(notes, path, text)
            if text is None:
                continue
            try:
                state = _wi_entries.entry_state_of(path, text)
            except ActionableError:
                state = "unknown"
            effective[path.name] = (path, state)
    return (
        [effective[name] for _, name in names if name in effective],
        [requested for requested, name in names if name not in effective],
    )


def _confirmed_exit_owners(
    notes: pathlib.Path, candidates: list[_wi_entries.EntryRecord], incoming: set[pathlib.Path]
) -> dict[pathlib.Path, _owner.Owner]:
    owners = {}
    confirmed: dict[str, dict[str, _owner.Owner]] = {}
    for path, _, text, _, _ in candidates:
        if (owner := _owner.from_text(text)) is None:
            continue
        confirmed.setdefault(path.name, {})[text] = owner
        if path not in incoming and path.is_file() and path.read_text(encoding="utf-8") == text:
            owners[path] = owner

    for path in sorted(incoming):
        texts = confirmed.get(path.name)
        if not texts:
            continue
        parts = path.relative_to(notes).parts
        dated = (
            len(parts) == 3
            and len(parts[0]) == 4
            and len(parts[1]) == 2
            and all(part.isascii() and part.isdecimal() for part in parts[:2])
            and (DATED_NAME.fullmatch(path.name) is None or parts[:2] == (path.name[:4], path.name[4:6]))
        )
        if not dated and _legacy.legacy_entry_layout(path.relative_to(notes)) is None:
            continue
        text = _project_legacy_text(notes, path, _upstream_entry_text(notes, path))
        if text is not None and (owner := texts.get(text)) is not None:
            owners[path] = owner
    return owners


def synchronize_named_owner_check(
    private_notes: pathlib.Path,
    action: str,
    filenames: list[str],
    state: str | None,
    *,
    skip_push: bool,
) -> dict[pathlib.Path, _owner.Owner]:
    names = _wi_entries.validate_named_filenames(private_notes, filenames)
    records, _ = _wi_entries.read_named_entries(private_notes, names, target_repo=None)
    prior = _owner.snapshot(record[0] for record in records)
    if _wi_sync.has_remote(private_notes) and (state == WI_STATE_PROCESSING or (state is None and action != "hold")):
        normalized_names = {name for _, name in names}

        def validate_pending(incoming: set[pathlib.Path]) -> None:
            projected, missing = _project_named_transition_inputs(private_notes, names, records, incoming)
            _select_transition_paths(action, state, projected, missing, missing_is_conflict=False, actor_is_agent=True)

        def before_update() -> None:
            _guard_dirty_exit(
                private_notes,
                lambda incoming: _named_exit_owners(
                    private_notes, normalized_names, {record[0] for record in records}, prior, incoming
                ),
                skip_push=skip_push,
                prior_paths=prior.keys(),
                validate_pending=validate_pending,
            )

        _wi_sync.synchronize_owner_check(private_notes, before_update=before_update)
    else:
        _wi_sync.synchronize_owner_check(private_notes)
    return prior


def guard_confirmed_exit(notes: pathlib.Path, candidates: list[_wi_entries.EntryRecord], *, skip_push: bool) -> None:
    _guard_dirty_exit(notes, lambda incoming: _confirmed_exit_owners(notes, candidates, incoming), skip_push=skip_push)
