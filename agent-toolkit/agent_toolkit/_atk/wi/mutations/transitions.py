from __future__ import annotations

import argparse
import dataclasses
import datetime
import pathlib
import shlex
import typing
import uuid

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import attachments as _attachments
from agent_toolkit._atk.wi import bulk as _bulk
from agent_toolkit._atk.wi import effect_check as _effect_check
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import processing_owner as _owner
from agent_toolkit._atk.wi import show as _wi_show
from agent_toolkit._atk.wi import snapshot as _wi_snapshot
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.constants import (
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_AWI,
    normalized_wi_type,
)
from agent_toolkit._atk.wi.entries import CommitMetadata
from agent_toolkit._atk.wi.mutations import transition_preflight as _preflight
from agent_toolkit._atk.wi.mutations.targets import (
    atomic_write_text,
    candidate_local_worktree,
    commit_values_by_path,
)
from agent_toolkit._atk.wi.web_input import WebInputError


def _update_transition_metadata(
    paths: list[pathlib.Path],
    *,
    action: str,
    now: datetime.datetime,
    cooldown_days: int | None,
) -> None:
    if action not in {"start-processing", "return-to-inbox"}:
        return
    for path in paths:
        text = path.read_text(encoding="utf-8")
        parsed = _frontmatter.parse_frontmatter(text)
        if parsed is None:
            continue
        data, body = parsed
        if action == "return-to-inbox" and cooldown_days is not None:
            deadline = now.astimezone(datetime.UTC) + datetime.timedelta(days=cooldown_days)
            data["cooldown_until"] = deadline.isoformat()
        else:
            data.pop("cooldown_until", None)
        updated = _frontmatter.serialize_frontmatter(data, body)
        if updated != text:
            atomic_write_text(path, updated)


def _apply_transition(
    private_notes: pathlib.Path,
    paths: list[pathlib.Path],
    *,
    action: str,
    now: datetime.datetime,
    note: str | None,
    commit_values: dict[pathlib.Path, CommitMetadata | list[CommitMetadata] | None],
    cooldown_days: int | None,
    effect_check: str | None,
    effect_check_reason: str | None,
    processing_owner: _owner.Owner | None = None,
) -> None:
    del private_notes
    destination_name = {
        "start-processing": WI_STATE_PROCESSING,
        "return-to-inbox": WI_STATE_INBOX,
        "hold": WI_STATE_HOLD,
        "unhold": WI_STATE_INBOX,
        "adopt": WI_STATE_ADOPTED,
        "reject": WI_STATE_REJECTED,
    }.get(action)
    if destination_name is None:
        for path in paths:
            path.unlink()
        return
    tracked_awis = {
        path
        for path in paths
        if effect_check is not None
        and action == "adopt"
        and commit_values[path]
        and _wi_entries.entry_type_of(path, path.read_text(encoding="utf-8")) == WI_TYPE_AWI
    }
    _effect_check.validate_adoption_effect(effect_check, effect_check_reason)
    if processing_owner is not None:
        _owner.remember_process(processing_owner)
    _update_transition_metadata(paths, action=action, now=now, cooldown_days=cooldown_days)
    for path in paths:
        if action in {"adopt", "reject"}:
            _wi_entries.stamp_result(
                path,
                outcome=destination_name,
                now=now,
                commit=commit_values[path],
                note=note,
                effect_check=effect_check if path in tracked_awis else None,
                effect_check_reason=effect_check_reason.strip() if path in tracked_awis and effect_check_reason else None,
            )
        parsed = _frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        data, body = parsed
        if action in {"return-to-inbox", "hold"} and _wi_entries.entry_state_of(path) in {WI_STATE_ADOPTED, WI_STATE_REJECTED}:
            body = _wi_entries.without_last_result_section(body)
        data["state"] = destination_name
        if destination_name != WI_STATE_PROCESSING:
            data.pop(_owner.KEY, None)
        elif processing_owner is not None:
            data[_owner.KEY] = dataclasses.asdict(processing_owner)
        if path in tracked_awis:
            data["effect_check"] = effect_check
        atomic_write_text(path, _frontmatter.serialize_frontmatter(data, body))


def _inbox_names_with_commit(
    states: dict[pathlib.Path, str],
    commit_values: dict[pathlib.Path, CommitMetadata | list[CommitMetadata] | None],
) -> list[str]:
    return [path.name for path, state in states.items() if state == WI_STATE_INBOX and commit_values[path]]


def _warn_skipped_processing(filenames: list[str]) -> None:
    for filename in filenames:
        _outcome.report_warning(
            f"{filename}は作業を示すcommitがあるのに処理中（processing）を経ずにinboxから終了した",
            next_action="次回から項目の作業に着手する時点で`atk wi start-processing <ファイル名>`を実行してください",
        )


def _transition_commit_message(action: str, count: int, note: str | None) -> str:
    item_word = "entry" if count == 1 else "entries"
    note_suffix = f" (理由: {note})" if action == "remove" and note else ""
    if action == "start-processing":
        # 同じ親・内容・時刻でcommitしても、別ホストの着手を同じcommitとして受け付けない。  # pyfltr: allow-comment
        return f"chore: start processing {count} {item_word}\n\nWI-Claim: {uuid.uuid4().hex}"
    return {
        "return-to-inbox": f"chore: return {count} {item_word} to inbox",
        "hold": f"chore: hold {count} {item_word}",
        "unhold": f"chore: unhold {count} {item_word}",
        "adopt": f"chore: process {count} {item_word} (adopted)",
        "reject": f"chore: process {count} {item_word} (rejected)",
        "remove": f"chore: remove {count} {item_word}{note_suffix}",
    }[action]


def transition_entries(
    private_notes: pathlib.Path,
    *,
    action: str,
    filenames: list[str],
    now: datetime.datetime,
    target_repo: str | typing.Iterable[str] | None = None,
    note: str | None = None,
    commit: str | list[str] | None = None,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
    force: bool = False,
    state: str | None = None,
    expected_content: str | None = None,
    cooldown_days: int | None = None,
    local_worktree: pathlib.Path | None = None,
    skip_push: bool = False,
    actor_is_agent: bool = False,
    inbox_with_commit: list[str] | None = None,
    effect_check: str | None = None,
    effect_check_reason: str | None = None,
) -> list[str]:
    _preflight.validate_transition_options(
        action,
        filenames,
        state=state,
        expected_content=expected_content,
        cooldown_days=cooldown_days,
    )
    inbox_dir = private_notes / WI_STATE_INBOX
    _wi_filenames.validate_filenames_only(filenames, inbox_dir)
    with storage.mutation(private_notes, push_pending=True, skip_push=skip_push) as mutation:
        check_owner = actor_is_agent and action in _owner.EXIT_ACTIONS
        prior = (
            _preflight.synchronize_named_owner_check(private_notes, action, filenames, state, skip_push=skip_push)
            if check_owner
            else {}
        )
        missing_is_conflict = action == "remove" and expected_content is not None
        paths = _preflight.resolve_transition_paths(
            private_notes,
            action,
            filenames,
            state,
            missing_is_conflict=missing_is_conflict,
            actor_is_agent=actor_is_agent,
        )
        guarded = _preflight.verify_exit_owner(private_notes, paths, skip_push=skip_push, previous=prior) if check_owner else {}
        _preflight.validate_transition_targets(
            paths,
            action=action,
            target_repo=target_repo,
            expected_content=expected_content,
            cooldown_days=cooldown_days,
            force=force,
        )
        commit_values: dict[pathlib.Path, CommitMetadata | list[CommitMetadata] | None] = (
            commit_values_by_path(paths, commit, local_worktree)
            if action in {"adopt", "reject"}
            else {path: None for path in paths}
        )
        if inbox_with_commit is not None:
            inbox_with_commit.extend(
                _inbox_names_with_commit({path: _wi_entries.entry_state_of(path) for path in paths}, commit_values)
            )
        attachment_paths = _attachments.paths_for_removal(private_notes, paths) if action == "remove" else []
        _apply_transition(
            private_notes,
            paths,
            action=action,
            now=now,
            note=note,
            commit_values=commit_values,
            cooldown_days=cooldown_days,
            effect_check=effect_check,
            effect_check_reason=effect_check_reason,
            processing_owner=_owner.current() if actor_is_agent and action == "start-processing" else None,
        )
        for path in attachment_paths:
            path.unlink()
        message = _transition_commit_message(action, len(paths), note)
        changed = [str(path.relative_to(private_notes)) for path in (*paths, *attachment_paths)]
        if guarded:
            mutation.commit_guarded(message, changed, lambda: _owner.verify_upstream(private_notes, guarded))
        elif action == "start-processing":
            mutation.commit(message, changed, exclusive_claim=True)
        else:
            mutation.commit(message, changed)
    return [path.name for path in paths]


def _single_target_repo(target_repo: str | typing.Iterable[str] | None) -> str | None:
    if target_repo is None or isinstance(target_repo, str):
        return target_repo
    values = tuple(target_repo)
    return values[0] if len(values) == 1 else None


def _bulk_transition(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    now: datetime.datetime,
    *,
    action: str,
) -> list[str]:
    note = getattr(args, "note", None)
    commit = getattr(args, "commit", None)
    skip_push = getattr(args, "skip_push", False)
    cooldown_days = getattr(args, "cooldown_days", None)
    local_worktree = candidate_local_worktree(_single_target_repo(args.target_repo)) if commit is not None else None
    inbox_with_commit: list[str] = []
    actor_is_agent = is_agent_environment()

    def before_owner_update(candidates: list[_wi_entries.EntryRecord]) -> None:
        _preflight.guard_confirmed_exit(private_notes, candidates, skip_push=skip_push)

    def apply_fn(notes: pathlib.Path, candidates: list[_wi_entries.EntryRecord]) -> list[str]:
        paths = [entry[0] for entry in candidates]
        guarded = (
            _preflight.verify_exit_owner(notes, paths, skip_push=skip_push)
            if actor_is_agent and action in _owner.EXIT_ACTIONS
            else {}
        )
        # 個別指定と同じ内容検証を適用の直前へ置く。`--cooldown-days`の対象種別の制約もここが判定する。
        # processing状態の保護は候補の確認時に`bulk`が判定済みのため、ここでは再判定しない。
        _preflight.validate_transition_targets(
            paths,
            action=action,
            target_repo=args.target_repo,
            expected_content=None,
            cooldown_days=cooldown_days,
            force=True,
        )
        commit_values = commit_values_by_path(paths, commit, local_worktree)
        inbox_with_commit.extend(_inbox_names_with_commit({entry[0]: entry[3] for entry in candidates}, commit_values))
        _apply_transition(
            notes,
            paths,
            action=action,
            now=now,
            note=note,
            commit_values=commit_values,
            cooldown_days=cooldown_days,
            effect_check=getattr(args, "effect_check", None),
            effect_check_reason=getattr(args, "effect_check_reason", None),
            processing_owner=_owner.current() if actor_is_agent and action == "start-processing" else None,
        )
        message = _transition_commit_message(action, len(paths), note)
        changed = [str(path.relative_to(notes)) for path in paths]
        if guarded:
            _wi_sync.commit_guarded(notes, message, changed, lambda: _owner.verify_upstream(notes, guarded))
        else:
            _wi_sync.commit_and_push(
                notes,
                message,
                changed,
                skip_push=skip_push,
                **({"exclusive_claim": True} if action == "start-processing" else {}),
            )
        return [path.name for path in paths]

    filenames = _bulk.bulk_apply_entries(
        private_notes,
        action=action,
        target_repo=args.target_repo,
        assume_yes=args.yes,
        force=getattr(args, "force", False),
        skip_pull=args.skip_pull,
        status=args.status,
        entry_type=args.type,
        answered=args.answered,
        source=args.source,
        actor_is_agent=actor_is_agent,
        apply_fn=apply_fn,
        before_owner_update=before_owner_update,
    )
    if action == "adopt":
        _warn_skipped_processing(inbox_with_commit)
    return filenames


def _report_user_fields(private_notes: pathlib.Path, filenames: list[str]) -> None:
    if not is_agent_environment():
        return
    for filename in filenames:
        path = _wi_entries.entry_path(private_notes, filename)
        text = path.read_text(encoding="utf-8")
        parsed = _frontmatter.parse_frontmatter(text)
        kind = normalized_wi_type(parsed[0].get("type")) if parsed is not None else None
        field = _wi_show.user_field_location(text, kind)
        if field is not None:
            section, line = field
            command = shlex.join(["atk", "wi", "show", filename, "--section", section])
            print(f"記入欄: {filename} ## {section} あり 開始行: {line}（保存本文上の1始まり） 読取: {command}")


def cmd_adopt(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="adopt")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をadoptedへ移した")
            for filename in filenames:
                print(_wi_entries.entry_path(private_notes, filename))
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "adopt")
    local_worktree = candidate_local_worktree(_single_target_repo(args.target_repo)) if args.commit is not None else None
    inbox_with_commit: list[str] = []
    filenames = transition_entries(
        private_notes,
        action="adopt",
        actor_is_agent=is_agent_environment(),
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        note=args.note,
        commit=args.commit,
        local_worktree=local_worktree,
        skip_push=args.skip_push,
        inbox_with_commit=inbox_with_commit,
        effect_check=getattr(args, "effect_check", None),
        effect_check_reason=getattr(args, "effect_check_reason", None),
    )
    _warn_skipped_processing(inbox_with_commit)
    _outcome.report_success(f"{len(filenames)}件をadoptedへ移した")
    for filename in filenames:
        print(_wi_entries.entry_path(private_notes, filename))
    _report_user_fields(private_notes, filenames)


def cmd_reject(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="reject")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をrejectedへ移した")
            for filename in filenames:
                print(_wi_entries.entry_path(private_notes, filename))
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "reject")
    local_worktree = candidate_local_worktree(_single_target_repo(args.target_repo)) if args.commit is not None else None
    filenames = transition_entries(
        private_notes,
        action="reject",
        actor_is_agent=is_agent_environment(),
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        note=args.note,
        commit=args.commit,
        state=WI_STATE_INBOX if args.if_inbox else None,
        local_worktree=local_worktree,
        skip_push=args.skip_push,
    )
    _outcome.report_success(f"{len(filenames)}件をrejectedへ移した")
    for filename in filenames:
        print(_wi_entries.entry_path(private_notes, filename))
    _report_user_fields(private_notes, filenames)


def cmd_start_processing(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="start-processing")
        if filenames:
            _wi_snapshot.remember_processing_started(private_notes, filenames)
            _outcome.report_success(f"{len(filenames)}件をprocessingへ移した: {', '.join(filenames)}")
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "start-processing")
    filenames = transition_entries(
        private_notes,
        action="start-processing",
        actor_is_agent=is_agent_environment(),
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
    )
    _wi_snapshot.remember_processing_started(private_notes, filenames)
    _outcome.report_success(f"{len(filenames)}件をprocessingへ移した: {', '.join(filenames)}")
    _report_user_fields(private_notes, filenames)


def cmd_take_over(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    actor = _owner.current()
    filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "take-over")
    _wi_filenames.validate_filenames_only(filenames, private_notes)
    with _wi_sync.repo_lock(private_notes):
        _wi_sync.ensure_mutation_allowed(private_notes)
        paths = _preflight.resolve_transition_paths(
            private_notes,
            "return-to-inbox",
            filenames,
            WI_STATE_PROCESSING,
            missing_is_conflict=False,
            actor_is_agent=False,
        )
        previous = _owner.snapshot(paths)
        if len(previous) != len(paths):
            raise WebInputError(
                "担当の記録が無い項目は引き継げません",
                next_action="旧書式の項目であれば現在の担当を確かめてから従来どおり処理する",
            )
        _wi_sync.synchronize_owner_check(private_notes)
        if _owner.snapshot(path for path in paths if path.is_file()) != previous:
            raise WebInputError(
                "取得後に対象の状態か担当が変わりました", next_action="`atk wi show --pull`で現在の状態と担当を確認する"
            )
        if _wi_sync.has_remote(private_notes):
            _owner.verify_upstream(private_notes, previous)
        _wi_sync.ensure_guarded_update_clean(private_notes)
        updates = {}
        for path, owner in previous.items():
            handoff = _owner.takeover_note(path, owner, actor, args.reason)
            parsed = _frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
            assert parsed is not None
            data, body = parsed
            if actor is not None:
                data[_owner.KEY] = dataclasses.asdict(actor)
            else:
                data.pop(_owner.KEY, None)
            updates[path] = _frontmatter.serialize_frontmatter(data, _wi_entries.append_result_lines(body, [handoff]))
        if actor is not None:
            _owner.remember_process(actor)
        for path, text in updates.items():
            atomic_write_text(path, text)
        _wi_sync.commit_guarded(
            private_notes,
            f"chore: take over {len(paths)} WI",
            [str(path.relative_to(private_notes)) for path in paths],
            lambda: _owner.verify_upstream(private_notes, previous),
        )
    if actor is not None:
        _outcome.report_success(f"{len(paths)}件の担当を{actor}へ移した: {', '.join(path.name for path in paths)}")
    else:
        _outcome.report_success(f"{len(paths)}件の担当を解除した: {', '.join(path.name for path in paths)}")


def cmd_hold(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="hold")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をholdへ移した: {', '.join(filenames)}")
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "hold")
    filenames = transition_entries(
        private_notes,
        action="hold",
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        state=args.state,
        actor_is_agent=is_agent_environment(),
    )
    _outcome.report_success(f"{len(filenames)}件をholdへ移した: {', '.join(filenames)}")
    _report_user_fields(private_notes, filenames)


def cmd_unhold(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="unhold")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をholdからinboxへ戻した: {', '.join(filenames)}")
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "unhold")
    filenames = transition_entries(
        private_notes,
        action="unhold",
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
    )
    _outcome.report_success(f"{len(filenames)}件をholdからinboxへ戻した: {', '.join(filenames)}")
    _report_user_fields(private_notes, filenames)


def cmd_return_to_inbox(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    """return-to-inboxサブコマンド: processingからinbox/へ戻しcommit・push。

    保留判定でprocessing化済みの対象を未処理状態へ戻す用途で使う
    （`agent-toolkit:atk-mode/playbooks/process-wi-additions.md`「処理対象WIの追加」参照）。
    位置引数の重複は`_wi_filenames.dedup_positional_filenames`で除去し、除去件数が0より大きい場合は警告する。
    """
    if args.all:
        filenames = _bulk_transition(args, private_notes, now, action="return-to-inbox")
        if filenames:
            _outcome.report_success(f"{len(filenames)}件をinboxへ差し戻した: {', '.join(filenames)}")
            _report_user_fields(private_notes, filenames)
        return
    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "return-to-inbox")
    filenames = transition_entries(
        private_notes,
        action="return-to-inbox",
        actor_is_agent=is_agent_environment(),
        filenames=args.filenames,
        now=now,
        target_repo=args.target_repo,
        state=args.state,
        cooldown_days=args.cooldown_days,
    )
    _outcome.report_success(f"{len(filenames)}件をinboxへ差し戻した: {', '.join(filenames)}")
    _report_user_fields(private_notes, filenames)


def cmd_rm(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    if args.all:
        filenames = _bulk.remove_all_entries(
            private_notes,
            target_repo=args.target_repo,
            assume_yes=args.yes,
            force=args.force,
            note=args.note,
            skip_pull=args.skip_pull,
            status=args.status,
            entry_type=args.type,
            answered=args.answered,
            source=args.source,
            actor_is_agent=is_agent_environment(),
        )
        if filenames:
            _outcome.report_success(f"{len(filenames)}件を削除した: {', '.join(filenames)}")
        return

    args.filenames = _wi_filenames.dedup_positional_filenames(args.filenames, "rm")
    filenames = transition_entries(
        private_notes,
        action="remove",
        filenames=args.filenames,
        now=datetime.datetime.now(),
        target_repo=args.target_repo,
        force=args.force,
        note=args.note,
        state=args.state,
        actor_is_agent=is_agent_environment(),
    )
    _outcome.report_success(f"{len(filenames)}件を削除した: {', '.join(filenames)}")
