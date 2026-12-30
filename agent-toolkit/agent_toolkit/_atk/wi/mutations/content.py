from __future__ import annotations

import argparse
import contextlib
import datetime
import os
import pathlib
import re
import sys
from collections.abc import Callable

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import add_drafts as _add_drafts
from agent_toolkit._atk.wi import add_reports as _add_reports
from agent_toolkit._atk.wi import add_validation as _add_validation
from agent_toolkit._atk.wi import attachment_references as _attachment_references
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import cli_input as _wi_cli_input
from agent_toolkit._atk.wi import constants as _constants
from agent_toolkit._atk.wi import defect_origin, high_reason, prevention
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import user_comment as _user_comment
from agent_toolkit._atk.wi import uwi_body as _uwi_body
from agent_toolkit._atk.wi import uwi_scan as _uwi_scan
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.constants import (
    DETAILED_KEY,
    WI_STATE_INBOX,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.mutations.entry_edit import (
    _BROKEN_STORED_NEXT_ACTION,
    _USER_COMMENT_BROKEN_NEXT_ACTION,
    _message_starts_result_heading,
    _move_user_comment,
    _normalize_agent_edit_source,
    _preserve_agent_user_comment,
    _read_expected_user_comment,
    _reject_agent_user_comment_message,
    _require_interactive_awi_metadata,
    _require_unchanged_draft_retry_fingerprint,
    _validate_merge_settings,
    append_key_next_action,
    reject_incomplete_policy,
    require_visible_user_comment,
    result_heading_offset,
)
from agent_toolkit._atk.wi.mutations.entry_edit import (
    _build_noninteractive_edit_content as _build_noninteractive_edit_content,
)
from agent_toolkit._atk.wi.mutations.entry_edit import (
    _reject_agent_user_comment_change as _reject_agent_user_comment_change,
)
from agent_toolkit._atk.wi.mutations.entry_edit import (
    append_entry_content as append_entry_content,
)
from agent_toolkit._atk.wi.mutations.entry_edit import (
    edit_entry_content as edit_entry_content,
)
from agent_toolkit._atk.wi.mutations.targets import (
    candidate_local_worktree,
    invalidate_repo_bound_metadata,
    resolve_editable_targets,
)
from agent_toolkit._atk.wi.repo import (
    resolve_repo_id,
    verify_target_repo_content,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import display_time
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.wi import history as _history
lazy from agent_toolkit._atk.wi.mutations import unread_appends as _unread_appends


def _resolve_edit_message(args: argparse.Namespace) -> str | None:
    if args.body_file is None:
        return None
    try:
        return _add.read_body_files([args.body_file])[0]
    except WebInputError as error:
        _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
        sys.exit(1)


_RECHECK = "\0recheck"
_WAIT_RELEASE = "\0wait-release"


def _apply_cooldown_edit(
    content: str,
    value: str,
    filename: str,
    reason: str | None = None,
    *,
    processing: bool = False,
    releases: tuple[str, ...] = (),
) -> str:
    parsed = _frontmatter.parse_frontmatter(content)
    if parsed is None:
        raise WebInputError(
            Check.DATA.explain("frontmatterが破損しているため期限を変更できません"),
            next_action=_BROKEN_STORED_NEXT_ACTION.format(name=filename),
        )
    data, body = parsed
    if not value:
        _waits.clear_deadline(data)
        if not is_agent_environment():
            _waits.reset_deferrals(data)
        return _frontmatter.serialize_frontmatter(data, body)
    entry_type = _constants.normalized_wi_type(data.get("type"))
    if entry_type != WI_TYPE_AWI:
        raise WebInputError(
            Check.MISTAKE.explain(f"冷却期限を設定できるのはAWIだけです（この項目の種別: {entry_type or '不明'}）"),
            next_action=(
                "AWIを指定して再実行する。"
                f"この項目に保存済みの期限を除く場合は`atk wi edit {filename} --cooldown-until ''`で解除する"
            ),
        )
    if value == _RECHECK:
        _waits.set_recheck(data, body, filename, datetime.datetime.now(datetime.UTC))
    elif value == _WAIT_RELEASE:
        _waits.set_release_wait(data, releases, body, filename, datetime.datetime.now(datetime.UTC))
    else:
        if processing:
            _waits.count_deferral(data, filename)
        _waits.set_known_deadline(
            data,
            _add.normalize_cooldown_until(value),
            _waits.require_cooldown_reason(reason, deadline_option="--cooldown-until"),
        )
    return _frontmatter.serialize_frontmatter(data, body)


def _mark_detailed(content: str, filename: str) -> str:
    parsed = _frontmatter.parse_frontmatter(content)
    assert parsed is not None
    data, body = parsed
    if _constants.normalized_wi_type(data.get("type")) != WI_TYPE_AWI:
        raise WebInputError(
            Check.MISTAKE.explain(f"詳細化済みの印を付けられるのはAWIだけです: {filename}"),
            next_action="--detailを外して保存する",
        )
    data[DETAILED_KEY] = True
    return _frontmatter.serialize_frontmatter(data, body)


def _print_cooldown_result(content: str) -> None:
    parsed = _frontmatter.parse_frontmatter(content)
    assert parsed is not None
    until = parsed[0].get("cooldown_until")
    print(f"    cooldown_until: {display_time.local_iso(until) if isinstance(until, str) else 'なし'}")
    basis = _waits.basis_line(parsed[0])
    if basis is not None:
        print(f"    {basis}")


def _apply_edit_draft_basis(content: str, args: argparse.Namespace) -> str:
    parsed = _frontmatter.parse_frontmatter(content)
    assert parsed is not None
    metadata, body = parsed
    repo = metadata.get("target_repo")
    worktree = candidate_local_worktree(args.target_repo)
    if not isinstance(repo, str) or worktree is None or resolve_repo_id(str(worktree)) != repo:
        raise WebInputError(
            Check.MISTAKE.explain("起草の基点を照合するworktreeが編集後のtarget_repoと一致しない"),
            next_action="宛先worktreeへ移動し、--target-repoを付けずに同じ原稿と基点で再実行する",
        )
    branch = _wi_branches.resolve_for_save(repo, _wi_branches.stored(content), _wi_branches.registry())
    ref, oid = args.draft_base
    basis = _add_drafts.DraftBasis(repo, worktree, ref, oid, force=args.force)
    try:
        basis.verify(branch, [body])
    except _add_drafts.BasisMismatch as error:
        if not args.dry_run:
            raise
        _outcome.report_warning(f"保存時は拒否される: {error.reason}", next_action=error.next_action)
    metadata["target_commit"] = basis.oid
    return _frontmatter.serialize_frontmatter(metadata, body)


def cmd_edit(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    with _add.saving_dry_run_output() if args.dry_run else contextlib.nullcontext() as output_directory:
        _cmd_edit(args, private_notes, output_directory=output_directory)


def _cmd_edit(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    *,
    output_directory: Callable[[], pathlib.Path] | None = None,
) -> None:
    if args.draft_base is not None and getattr(args, "target_repo_defaulted", False):
        args.target_repo = None
    recheck = bool(getattr(args, "recheck", False))
    try:
        releases = _waits.normalize_releases(getattr(args, "wait_release", None))
        _waits.validate_cooldown_options(
            args.cooldown_until or None,
            getattr(args, "cooldown_reason", None),
            recheck,
            deadline_option="--cooldown-until",
            releases=releases,
        )
    except WebInputError as error:
        _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
        sys.exit(1)
    deadline = _RECHECK if recheck else _WAIT_RELEASE if releases else args.cooldown_until
    deadline_option = "--recheck" if recheck else "--wait-release" if releases else "--cooldown-until"
    if args.dry_run:
        if deadline is not None:
            args.subparser.error(f"--dry-runは{deadline_option}と併用できません。")
        if args.append and args.opening_output is not None:
            args.subparser.error(
                "--append --dry-runでは--opening-outputを指定できません。追記本文は標準出力で確認してください。"
            )
        if args.filename is None or args.body_file is None:
            args.subparser.error("--dry-runではFILENAMEと--body-fileを指定してください。")
    message = _resolve_edit_message(args)
    if deadline is not None:
        if args.filename is None:
            args.subparser.error(f"{deadline_option}ではFILENAMEを指定してください。")
        if args.append:
            args.subparser.error(f"{deadline_option}は--appendと併用できません。")
    if getattr(args, "detail", False):
        if args.append or deadline is not None:
            args.subparser.error("--detailは--append・--cooldown-until・--recheck・--wait-releaseと併用できません。")
        if args.filename is None or message is None:
            args.subparser.error("--detailではFILENAMEと--body-fileを指定してください。")
    if args.move_user_comment is not None:
        if args.append:
            args.subparser.error("--move-user-commentは--appendと併用できません。")
        if args.filename is None or message is None:
            args.subparser.error("--move-user-commentではFILENAMEと--body-fileを指定してください。")
    if args.append:
        if args.filename is None or message is None:
            args.subparser.error("--appendではFILENAMEと--body-fileを指定してください。")
        assert message is not None
    elif message is not None and args.filename is None:
        args.subparser.error("--body-fileを指定する場合はFILENAMEも指定してください。")
    if getattr(args, "from_wi", None) and not args.append:
        args.subparser.error("--from-wiは--appendと一緒に指定する")
    if args.drop_append and (message is None or args.append or deadline is not None):
        args.subparser.error("--drop-appendは--body-fileによるAWIの本文置換に指定してください。")
    if args.force and args.draft_base is None:
        args.subparser.error("--forceには--draft-baseを指定してください。")
    if args.draft_base is not None and (message is None or args.append or deadline is not None):
        args.subparser.error("--draft-baseは--body-fileによるAWIの本文置換に指定してください。")
    if args.append:
        assert message is not None
        cmd_append(args, private_notes, message, dry_run=args.dry_run)
        return
    if message is not None and _reject_agent_user_comment_message(message):
        sys.exit(1)
    editor = None
    if message is None and deadline is None:
        editor = os.environ.get("EDITOR")
        if not editor:
            _outcome.report_failure("$EDITORが未設定のため編集できない", next_action="$EDITORを設定するか--body-fileを指定する")
            sys.exit(1)
    inbox_dir = private_notes / WI_STATE_INBOX
    with _wi_sync.repo_lock(private_notes):
        if args.filename is None:
            _wi_sync.pull(private_notes)
            candidates = sorted(
                (record[0] for record in _wi_entries.iter_entries(private_notes, (WI_STATE_INBOX,), None, archive_states=())),
                key=lambda p: p.name,
            )
            if not candidates:
                _outcome.report_failure(
                    "inboxが空のため編集対象が無い", next_action="FILENAMEを指定するか項目を投入する", check=Check.MISTAKE
                )
                sys.exit(2)
            path = candidates[-1]
            snapshot = path.read_bytes()
        else:
            _wi_filenames.validate_filenames_only([args.filename], inbox_dir)
            if not args.dry_run:
                _wi_sync.pull(private_notes)
            named, _ = _wi_entries.read_named_entries(
                private_notes, _wi_entries.validate_named_filenames(private_notes, [args.filename]), target_repo=None
            )
            if named and named[0][3] == _constants.WI_STATE_ADOPTED and _uwi_scan.is_report(named[0][2]):
                path = named[0][0]
                snapshot = named[0][2].encode()
            else:
                path = resolve_editable_targets([args.filename], private_notes)[0]
                snapshot = path.read_bytes()
        original = _frontmatter.decode_entry_text(snapshot)
        editing_body = message is not None or deadline is None
        normalized_target_repo = resolve_repo_id(args.target_repo) if args.target_repo is not None else None
        verify_target_repo_content(path, original, normalized_target_repo)
    original = _frontmatter.decode_entry_text(snapshot)
    tmp_path: pathlib.Path | None = None
    if message is None and deadline is None:
        assert editor is not None
        tmp_path = _wi_cli_input.copy_to_tempfile(snapshot)
        if not _wi_cli_input.run_editor(
            editor,
            tmp_path,
            next_action=(
                "エディターの設定を確かめて再実行するか、"
                f"編集した本文のファイルを`atk wi edit {path.name} --body-file <ファイル>`で渡す"
            ),
        ):
            sys.exit(1)
        edited = tmp_path.read_text(encoding="utf-8")
    elif message is not None:
        try:
            edited = _build_noninteractive_edit_content(path, original, message)
        except WebInputError as error:
            _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
            sys.exit(1)
        if args.move_user_comment is not None:
            _move_user_comment(original, edited, path.name, _read_expected_user_comment(args.move_user_comment))
        else:
            edited = _preserve_agent_user_comment(original, edited)
    else:
        edited = original
    if getattr(args, "detail", False):
        try:
            edited = _mark_detailed(edited, path.name)
        except WebInputError as error:
            _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
            sys.exit(1)
    if deadline is not None:
        try:
            edited = _apply_cooldown_edit(
                edited,
                deadline,
                path.name,
                getattr(args, "cooldown_reason", None),
                processing=_wi_entries.entry_state_of(path, original) == _constants.WI_STATE_PROCESSING,
                releases=releases,
            )
        except WebInputError as error:
            _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
            sys.exit(1)
    is_uwi = _wi_entries.entry_type_of(path, original) == WI_TYPE_UWI
    if is_uwi and args.draft_base is not None:
        args.subparser.error("--draft-baseはAWIに指定してください。")
    if is_uwi and args.drop_append:
        args.subparser.error("--drop-appendはAWIに指定してください。")
    partial: list[_unread_appends.Append] = []
    if message is not None and not is_uwi and is_agent_environment():
        partial = _reject_unread_appends(private_notes, path, original, edited, args.drop_append or [])

    def prepare_content(previous: str, updated: str) -> str:
        updated = invalidate_repo_bound_metadata(previous, updated)
        return _apply_edit_draft_basis(updated, args) if args.draft_base is not None else updated

    from agent_toolkit._atk.wi import merge_verification

    original_merge = merge_verification.merge_input(original)
    merge = merge_verification.merge_input(edited)
    merge_cleared = message is not None and not is_uwi and original_merge is not None and merge is None
    if merge is not None and merge != original_merge:
        try:
            merge_verification.validate_input(merge)
        except ActionableError as error:
            _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
            sys.exit(1)
    if editing_body:
        draft = message if message is not None else edited
        parsed_draft = _frontmatter.parse_frontmatter(draft)
        _add_reports.print_body_length(parsed_draft[1] if parsed_draft is not None else draft, path.name)
    if edited == original and not args.dry_run and args.draft_base is None:
        _wi_cli_input.discard_draft()
        _outcome.report_success("差分なし（変更は無い）")
        if deadline is not None:
            _print_cooldown_result(edited)
        return
    if message is None and _reject_agent_user_comment_change(original, edited):
        sys.exit(1)
    try:
        if tmp_path is not None:
            _require_unchanged_draft_retry_fingerprint(original, edited)
            if not is_uwi:
                _require_interactive_awi_metadata(original, edited)
            verify_target_repo_content(path, edited, normalized_target_repo, edited=True)
        edited = _normalize_agent_edit_source(original, edited)
        if args.dry_run:
            edited = prepare_content(original, edited)
        else:
            invalidate_repo_bound_metadata(original, edited)
        if message is not None or tmp_path is not None:
            reject_incomplete_policy(original, edited)
            metadata, body = _frontmatter.parse_frontmatter(edited) or ({}, edited)
            if not is_uwi:
                prevention.warn(path.name, metadata, body)
                defect_origin.warn(path.name, metadata, body)
                previous, _ = _frontmatter.parse_frontmatter(original) or ({}, "")
                high_reason.warn(path.name, metadata, body, previous=previous)
            _add_validation.warn_unfilled_placeholders(
                body,
                metadata,
                entry_type=_wi_entries.entry_type_of(path, original),
                target=f"{path.name}の本文",
            )
            if is_agent_environment():
                _add_validation.warn_temporary_paths(body, target=f"{path.name}の本文", saved=original)
    except WebInputError as error:
        _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
        sys.exit(1)
    attached_draft = _attached_draft(args, message if message is not None else edited) if editing_body else None
    if args.dry_run:
        assert message is not None
        assert args.body_file is not None
        try:
            assert attached_draft is not None
            attached_draft.changes(private_notes, path.name)
            _add.print_draft_openings(
                [message],
                [str(pathlib.Path(args.body_file).expanduser().resolve())],
                is_uwi=is_uwi,
                output_paths=args.opening_output,
                output_directory=output_directory,
            )
        except WebInputError as error:
            _outcome.report_failure(f"編集を拒否した: {error.reason}", next_action=error.next_action)
            sys.exit(1)
        target = f"{path.name}（保存するとAWIのマージ指定が外れる。対象リポジトリのGitブランチは変更しない）"
        _add.report_dry_run_result("編集前の検証", target if merge_cleared else path.name)
        _print_partial_appends(partial)
        if not is_uwi:
            _add.print_deferral_candidates([message], [str(pathlib.Path(args.body_file).expanduser().resolve())])
        if _replaces_requirements(args, original, edited, is_uwi=is_uwi, message=message):
            _add_reports.print_requirement_review_notice("本文の置換", path.name)
        return
    finalized_content: dict[str, str] = {}
    try:
        edit_entry_content(
            private_notes,
            state=_wi_entries.entry_state_of(path, original),
            filename=path.name,
            content=edited,
            target_repo=args.target_repo,
            expected_content=original,
            finalized_content=finalized_content,
            allow_terminal=_uwi_scan.is_report(original),
            check_request_body=editing_body,
            content_transformer=prepare_content,
            draft=attached_draft,
        )
    except WebInputError as error:
        _outcome.report_failure(f"編集を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    except RuntimeError:
        _outcome.report_failure(
            f"編集中に他プロセスが対象を変更した: {path.name}。編集は反映していない",
            next_action=(
                f"`atk wi show {path.name}`で変わった内容を読み、原稿へ反映してから再実行する"
                if tmp_path is None
                else f"再度atk wi edit {path.name}を実行し、残した編集内容を反映し直す"
            ),
            check=Check.DATA,
        )
        sys.exit(1)
    _wi_cli_input.discard_draft()
    change = "（AWIのマージ指定を解除した。対象リポジトリのGitブランチは変更していない）" if merge_cleared else ""
    _outcome.report_success(f"編集を反映した: {path.name}{change}")
    _print_partial_appends(partial)
    details = _add.read_saved_entry_details(
        path,
        expected_body=finalized_content["content"],
    )
    if editing_body:
        before = _frontmatter.parse_frontmatter(original)
        previous_commit = before[0].get("target_commit") if before is not None else None
        if previous_commit is not None and details.get("target_commit") is None:
            _outcome.report_info(
                f"宛先リポジトリかブランチの変更で旧target_commit {previous_commit} を除いた。"
                "調べ直した基点を記録するには--draft-base BRANCH OIDを指定する"
            )
        _add.print_entry_details(details)
        if not is_uwi:
            _add.print_deferral_candidates(
                [message if message is not None else finalized_content["content"]],
                [str(pathlib.Path(args.body_file).expanduser().resolve()) if args.body_file is not None else path.name],
            )
    if _replaces_requirements(args, original, finalized_content["content"], is_uwi=is_uwi, message=message):
        _add_reports.print_requirement_review_notice("本文の置換", path.name)
    if deadline is not None:
        _print_cooldown_result(finalized_content["content"])


def _reject_unread_appends(
    private_notes: pathlib.Path, path: pathlib.Path, original: str, edited: str, dropped: list[str]
) -> list[_unread_appends.Append]:
    found = _unread_appends.find(private_notes, path, current=original, draft=edited, dropped=dropped)
    if not found.missing and not found.unknown:
        return found.partial
    _lease.check_expired_owner(private_notes, path.name)
    reasons, actions = [], []
    if found.unknown:
        unknown = " ".join(f"--drop-append {value}" for value in found.unknown)
        reasons.append(f"指定したIDに当たる追記が無いため、保存していない: {'、'.join(found.unknown)}（{path.name}）")
        actions.append(f"`{unknown}`を外す")
    if found.missing:
        shown = "\n".join(f"追記 {item.id}（{item.saved_at}）:\n{item.text}" for item in found.missing)
        reasons.append(
            f"投入か前回の本文の置き換えの後に届いた追記が原稿に無いため、保存していない: {path.name}\n{shown}\n追記の終わり"
        )
        titles = "、".join(f"{item.id}「{item.title}」" for item in found.missing)
        actions.append(
            f"原稿に無い追記{len(found.missing)}件を`atk wi show {path.name}`で読む: {titles}。"
            "要る内容は原稿へ入れる。入れ終えたか不要と確かめた追記ごとに、今回の引数へ`--drop-append <ID>`を足す"
        )
    _outcome.report_failure("\n".join(reasons), next_action="。".join([*actions, "そのうえで再実行する"]), check=Check.MISTAKE)
    sys.exit(1)


def _print_partial_appends(partial: list[_unread_appends.Append]) -> None:
    for item in partial:
        lost = "\n".join(item.lost)
        _outcome.report_info(
            f"追記 {item.id}「{item.title}」のうち、次の行は原稿に無かった。要る内容なら足して保存し直す:\n{lost}"
        )


def _attached_draft(args: argparse.Namespace, text: str) -> _attachment_references.Draft:
    parsed = _frontmatter.parse_frontmatter(text)
    directory = (
        pathlib.Path(args.body_file).expanduser().absolute().parent if args.body_file is not None else pathlib.Path.cwd()
    )
    return _attachment_references.Draft(parsed[1] if parsed is not None else text, directory)


def _replaces_requirements(args: argparse.Namespace, original: str, edited: str, *, is_uwi: bool, message: str | None) -> bool:
    if is_uwi or message is None or not is_agent_environment():
        return False
    if getattr(args, "detail", False):
        before = _frontmatter.parse_frontmatter(original)
        if before is None or not _constants.is_detailed(before[0]):
            return False
    parsed = _frontmatter.parse_frontmatter(edited)
    return parsed is None or not _frontmatter.has_merge_branch(parsed[0])


def _print_append_review_notice(message: str, filename: str, entry_type: str | None) -> None:
    if entry_type != WI_TYPE_AWI or not is_agent_environment():
        return
    if (heading := _add_reports.appended_requirement_heading(message)) is not None:
        _add_reports.print_requirement_review_notice(f"追記の見出し「## {heading}」", filename)


def _prepare_awi_append(original: str, message: str, filename: str) -> tuple[str, str]:
    normalized = _frontmatter.normalize_newlines(message).removeprefix("\ufeff")
    parsed = _frontmatter.parse_frontmatter(normalized)
    if parsed is None:
        if normalized.startswith("---\n") and "\n---\n" in normalized[3:]:
            raise WebInputError(
                Check.MISTAKE.explain("AWIの追記原稿のfrontmatterを読めません"),
                next_action="先頭の区切りの間にマージの指定をYAMLのマッピングで書き直して再実行する",
            )
        return original, message
    updates, body = parsed
    if extra := updates.keys() - _constants.WI_MERGE_KEYS:
        raise WebInputError(
            Check.MISTAKE.explain(f"AWIの追記にはマージの指定以外のキーを書けません: {'・'.join(sorted(map(str, extra)))}"),
            next_action=append_key_next_action(set(map(str, extra))),
        )
    if _add_validation.body_is_effectively_empty(body):
        raise WebInputError(
            Check.MISTAKE.explain("追記の本文が空です"), next_action="frontmatterの後に追記する本文を書いて再実行する"
        )
    if not updates:
        return original, body
    stored = _frontmatter.parse_frontmatter(_frontmatter.normalize_newlines(original))
    if stored is None:
        raise WebInputError(
            Check.MISTAKE.explain(f"frontmatterが破損しているため編集できません: {filename}"),
            next_action=_BROKEN_STORED_NEXT_ACTION.format(name=filename),
        )
    metadata = {**stored[0], **updates}
    _validate_merge_settings(metadata, updates, message)
    boundary = re.search(r"(?:\r\n?|\n)---(?:\r\n?|\n)", original)
    assert boundary is not None
    return _frontmatter.serialize_frontmatter(metadata, original[boundary.end() :]), body


def cmd_append(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    message: str,
    *,
    dry_run: bool = False,
) -> None:
    assert args.filename is not None
    if _reject_agent_user_comment_message(message):
        sys.exit(1)

    inbox_dir = private_notes / WI_STATE_INBOX
    with _wi_sync.repo_lock(private_notes):
        _wi_filenames.validate_filenames_only([args.filename], inbox_dir)
        if not dry_run:
            _wi_sync.pull(private_notes)
        path = resolve_editable_targets([args.filename], private_notes)[0]
        snapshot = path.read_bytes()
        normalized_target_repo = resolve_repo_id(args.target_repo) if args.target_repo is not None else None
        normalized = _frontmatter.decode_entry_text(snapshot)
        verify_target_repo_content(path, normalized, normalized_target_repo)

    original = snapshot.decode("utf-8")
    entry_type = _wi_entries.entry_type_of(path, normalized)
    base = original
    if entry_type == WI_TYPE_AWI:
        base, message = _prepare_awi_append(original, message, path.name)
        if _reject_agent_user_comment_message(message):
            sys.exit(1)
    _add_validation.warn_unfilled_placeholders(
        message,
        (_frontmatter.parse_frontmatter(normalized) or ({}, normalized))[0],
        entry_type=entry_type,
        target="追記する本文",
    )
    if is_agent_environment():
        _add_validation.warn_temporary_paths(message, target="追記する本文", saved=normalized)
    archived: list[str] = []
    draft = message.encode("utf-8")
    if entry_type == WI_TYPE_AWI:
        current, archived = _history.split(message)
        draft = current.encode("utf-8")
    if entry_type == WI_TYPE_UWI:
        updated, inserted = _uwi_body.append_progress(original, message, filename=path.name)
        content, insertion = updated.encode("utf-8"), inserted.encode("utf-8")
    elif archived and not draft.strip():
        content, insertion = base.encode("utf-8"), b""
    else:
        agent = is_agent_environment()
        try:
            before_user_comment, saved_user_comment = _user_comment.split_before_user_comment(base)
        except _user_comment.UserCommentError:
            if agent:
                _outcome.report_failure(
                    _user_comment.AGENT_USER_COMMENT_EDIT_ERROR,
                    next_action=_USER_COMMENT_BROKEN_NEXT_ACTION.format(name=path.name),
                    check=Check.AUTHORITY,
                )
                sys.exit(1)
            before_user_comment, saved_user_comment = base, ""
        before = before_user_comment.encode("utf-8")
        result_offset = result_heading_offset(before_user_comment)
        if result_offset is not None and not agent:
            position, insertion = result_offset, draft + b"\n\n"
        else:
            needs_result_heading = agent and result_offset is None and not _message_starts_result_heading(draft.decode("utf-8"))
            boundary = "\n\n## 処理結果".encode() if needs_result_heading else b""
            position = len(before)
            insertion = boundary + b"\n\n" + draft + (b"\n\n" if saved_user_comment else b"")
        content = before[:position] + insertion + before[position:] + saved_user_comment.encode("utf-8")
        if saved_user_comment:
            require_visible_user_comment(base, content.decode("utf-8"))
    finalized_content: dict[str, str] = {}
    try:
        if sources := getattr(args, "from_wi", None):
            from agent_toolkit._atk.wi import origins

            data, body = _frontmatter.parse_frontmatter(content.decode()) or ({}, "")
            roots = origins.resolve(private_notes, sources)
            if path.name in roots or not data:
                raise WebInputError(Check.MISTAKE.explain("派生元を追加できない"), next_action="自分自身以外の元を指定する")
            data[origins.KEY] = list(dict.fromkeys([*origins.names(data), *roots]))
            content = _frontmatter.serialize_frontmatter(data, body).encode()
        append_entry_content(
            private_notes,
            state=_wi_entries.entry_state_of(path),
            filename=path.name,
            content=content,
            target_repo=args.target_repo,
            expected_content=snapshot,
            finalized_content=finalized_content,
            dry_run=dry_run,
            history=archived,
            draft=_attached_draft(args, message),
        )
    except WebInputError as error:
        _outcome.report_failure(f"追記を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    except RuntimeError:
        _outcome.report_failure(
            f"追記中に他プロセスが対象を変更した: {path.name}。指定した本文は反映していない",
            next_action="本文を確認し、同じコマンドで再実行する",
            check=Check.DATA,
        )
        sys.exit(1)
    if entry_type == WI_TYPE_AWI:
        saved = _frontmatter.parse_frontmatter(finalized_content["content"]) or ({}, "")
        prevention.warn(path.name, *saved)
        defect_origin.warn(path.name, *saved, draft=draft.decode("utf-8"))
    if dry_run:
        print(f"追記原稿: {pathlib.Path(args.body_file).expanduser().resolve()}")
        if archived:
            print("history.mdに保存する経緯:", *archived, sep="\n")
        print(f"挿入される追記本文（{path.name}）:")
        sys.stdout.write(insertion.decode("utf-8"))
        print("\n追記本文の終わり")
        _add.report_dry_run_result("追記前の検証", path.name)
        _add.print_deferral_candidates([finalized_content["content"]], [path.name], previous=original)
        _print_append_review_notice(message, path.name, entry_type)
        return
    _outcome.report_success(f"追記を反映した: {path.name}")
    if archived:
        print(f"経緯を{len(archived)}件保存した。`atk wi show {path.name} --history`で確認する。")
    _add.read_saved_entry_details(
        path,
        expected_body=finalized_content["content"],
    )
    _add.print_deferral_candidates([finalized_content["content"]], [path.name], previous=original)
    _print_append_review_notice(message, path.name, entry_type)
