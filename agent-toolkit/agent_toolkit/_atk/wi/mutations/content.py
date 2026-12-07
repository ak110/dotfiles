from __future__ import annotations

import argparse
import contextlib
import os
import pathlib
import subprocess
import sys
from collections.abc import Callable

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import add_drafts as _add_drafts
from agent_toolkit._atk.wi import add_validation as _add_validation
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import cli_input as _wi_cli_input
from agent_toolkit._atk.wi import constants as _constants
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import headings as _headings
from agent_toolkit._atk.wi import observation_update as _observation_update
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import user_comment as _user_comment
from agent_toolkit._atk.wi import uwi as _uwi
from agent_toolkit._atk.wi import uwi_body as _uwi_body
from agent_toolkit._atk.wi import uwi_scan as _uwi_scan
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.constants import (
    DETAILED_KEY,
    WI_COOLDOWN_REASON_KEY,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
    is_detailed,
)
from agent_toolkit._atk.wi.mutations.entry_edit import (
    _BROKEN_STORED_NEXT_ACTION,
    _USER_COMMENT_BROKEN_NEXT_ACTION,
    _check_edited_awi,
    _message_starts_result_heading,
    _move_user_comment,
    _normalize_agent_edit_source,
    _outside_fence_heading_offset,
    _preserve_agent_user_comment,
    _read_expected_user_comment,
    _reject_agent_user_comment_message,
    _require_interactive_awi_metadata,
    _require_unchanged_draft_retry_fingerprint,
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
    _resolve_state_targets,
    candidate_local_worktree,
    invalidate_repo_bound_metadata,
    resolve_editable_targets,
)
from agent_toolkit._atk.wi.repo import (
    resolve_repo_id,
    verify_target_repo_content,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.next_action import ActionableError


def _resolve_edit_message(args: argparse.Namespace) -> str | None:
    if args.body_file is None:
        return None
    try:
        return _add.read_body_files([args.body_file])[0]
    except WebInputError as error:
        _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
        sys.exit(1)


def _apply_cooldown_edit(content: str, value: str, filename: str, reason: str | None = None) -> str:
    """再処理抑制期限と解除の契機をAWIのfrontmatterへ設定し、空文字列では種別によらず両方を削除する。  pyfltr: allow-comment

    期限を適用するのはAWIだけであり、他の種別へ保存すると着手可否判定が不正期限として扱う。
    空文字列による削除は、保存済みの不正期限を修復できるよう種別と保存値の妥当性を問わず受理する。
    契機は期限の設定で必須とし、削除では保存時に期限と一緒に除かれる。
    """
    parsed = _frontmatter.parse_frontmatter(content)
    if parsed is None:
        raise WebInputError(
            "frontmatterが破損しているため期限を変更できません",
            next_action=_BROKEN_STORED_NEXT_ACTION.format(name=filename),
        )
    data, body = parsed
    if value:
        entry_type = _constants.normalized_wi_type(data.get("type"))
        if entry_type != WI_TYPE_AWI:
            raise WebInputError(
                f"再処理抑制期限を設定できるのはAWIだけです（この項目の種別: {entry_type or '不明'}）",
                next_action=(
                    "AWIを指定して再実行する。この項目に保存済みの期限を除く場合は"
                    f"`atk wi edit {filename} --cooldown-until ''`で解除する"
                ),
            )
        # 詳細画面の保存値で期限と契機が隣り合うよう、既存の位置から外して末尾へ並べる。 pyfltr: allow-comment
        data.pop("cooldown_until", None)
        data.pop(WI_COOLDOWN_REASON_KEY, None)
        data["cooldown_until"] = _add.normalize_cooldown_until(value)
        data[WI_COOLDOWN_REASON_KEY] = _waits.require_cooldown_reason(reason, deadline_option="--cooldown-until")
    else:
        data.pop("cooldown_until", None)
    return _frontmatter.serialize_frontmatter(data, body)


def _reject_agent_frozen_edit(path: pathlib.Path, *, message: str | None = None) -> None:
    if is_agent_environment() and _wi_entries.entry_state_of(path) == WI_STATE_HOLD:
        _reject_frozen_hold_edit(path, message)


def _reject_frozen_hold_edit(path: pathlib.Path, message: str | None) -> None:
    parsed = _frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    if parsed is None or _constants.normalized_wi_type(parsed[0].get("type")) != WI_TYPE_AWI:
        return
    if parsed[0].get("source") != "implement" and not is_detailed(parsed[0]):
        return
    if _is_merge_update(message):
        return
    _outcome.report_failure(
        "保留中の詳細化済みのAWIとimplementの保留AWIは実行レビューの収束まで計画の基準に使い、"
        "マージ用への更新（merge_branchを持つ本文）だけを受け付けるため、"
        f"エージェント環境から本文を置き換えられない: {path.name}",
        next_action=(
            "マージ用へ更新する場合は保留のままmerge_branchを持つ本文をatk wi edit --body-fileで渡す。"
            "実装中に確定した要件の変更は実行レビュー指摘管理表へ記録し、この項目へはatk wi edit --appendで追記する"
        ),
    )
    sys.exit(2)


def _is_merge_update(message: str | None) -> bool:
    if message is None:
        return False
    parsed = _frontmatter.parse_frontmatter(message)
    return parsed is not None and bool(parsed[0].get("merge_branch"))


def _mark_detailed(content: str, filename: str) -> str:
    parsed = _frontmatter.parse_frontmatter(content)
    assert parsed is not None
    data, body = parsed
    if _constants.normalized_wi_type(data.get("type")) != WI_TYPE_AWI:
        raise WebInputError(
            f"詳細化済みの印を付けられるのはAWIだけです: {filename}",
            next_action="--detailを外して保存する",
        )
    data[DETAILED_KEY] = True
    return _frontmatter.serialize_frontmatter(data, body)


def _print_cooldown_result(content: str) -> None:
    """確定本文に保存した期限だけを表示する。"""
    parsed = _frontmatter.parse_frontmatter(content)
    assert parsed is not None
    print(f"    cooldown_until: {parsed[0].get('cooldown_until', 'なし')}")
    if "cooldown_until" in parsed[0]:
        print(f"    cooldown_reason: {parsed[0].get(WI_COOLDOWN_REASON_KEY, '未記録')}")


def _apply_edit_draft_basis(content: str, args: argparse.Namespace) -> str:
    parsed = _frontmatter.parse_frontmatter(content)
    assert parsed is not None
    metadata, body = parsed
    repo = metadata.get("target_repo")
    worktree = candidate_local_worktree(args.target_repo)
    if not isinstance(repo, str) or worktree is None or resolve_repo_id(str(worktree)) != repo:
        raise WebInputError(
            "起草の基点を照合するworktreeが編集後のtarget_repoと一致しない",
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
    if args.dry_run:
        if args.cooldown_until is not None:
            args.subparser.error("--dry-runは--cooldown-untilと併用できません。")
        if args.append and args.opening_output is not None:
            args.subparser.error(
                "--append --dry-runでは--opening-outputを指定できません。追記本文は標準出力で確認してください。"
            )
        if args.filename is None or args.body_file is None:
            args.subparser.error("--dry-runではFILENAMEと--body-fileを指定してください。")
    message = _resolve_edit_message(args)
    if (request_id := getattr(args, "submit_binding", None)) is not None:
        if args.filename is None:
            args.subparser.error("--submit-bindingではFILENAMEを指定してください。")
        if (
            args.dry_run
            or args.cooldown_until is not None
            or getattr(args, "detail", False)
            or args.move_user_comment is not None
            or args.draft_base is not None
        ):
            args.subparser.error("--submit-bindingは単独か--appendとだけ併用できます。")
        if not args.append:
            if message is not None:
                args.subparser.error("--body-fileによる本文置換では、frontmatterのwi_submit_bindingsへ対応を書いてください。")
            _bind_submit_request(args, private_notes, request_id)
            return
    if args.cooldown_until is not None:
        if args.filename is None:
            args.subparser.error("--cooldown-untilではFILENAMEを指定してください。")
        if args.append:
            args.subparser.error("--cooldown-untilは--appendと併用できません。")
    try:
        if args.cooldown_until:
            _waits.require_cooldown_reason(getattr(args, "cooldown_reason", None), deadline_option="--cooldown-until")
        else:
            _waits.reject_reason_without_deadline(getattr(args, "cooldown_reason", None), deadline_option="--cooldown-until")
    except WebInputError as error:
        _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
        sys.exit(1)
    if getattr(args, "detail", False):
        if args.append or args.cooldown_until is not None:
            args.subparser.error("--detailは--appendおよび--cooldown-untilと併用できません。")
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
    if args.force and args.draft_base is None:
        args.subparser.error("--forceには--draft-baseを指定してください。")
    if args.draft_base is not None and (message is None or args.append or args.cooldown_until is not None):
        args.subparser.error("--draft-baseは--body-fileによるAWIの本文置換に指定してください。")
    if args.append:
        assert message is not None
        cmd_append(args, private_notes, message, dry_run=args.dry_run)
        return
    if message is not None and _reject_agent_user_comment_message(message):
        sys.exit(1)
    editor = None
    if message is None and args.cooldown_until is None:
        editor = os.environ.get("EDITOR")
        if not editor:
            _outcome.report_failure("$EDITORが未設定のため編集できない", next_action="$EDITORを設定するか--body-fileを指定する")
            sys.exit(1)
    inbox_dir = private_notes / WI_STATE_INBOX
    with _wi_sync.repo_lock(private_notes):
        if args.filename is None:
            _wi_sync.pull(private_notes)
            candidates = sorted(
                (record[0] for record in _wi_entries.iter_entries(private_notes, (WI_STATE_INBOX,), None)),
                key=lambda p: p.name,
            )
            if not candidates:
                _outcome.report_failure("inboxが空のため編集対象が無い", next_action="FILENAMEを指定するか項目を投入する")
                sys.exit(2)
            path = candidates[-1]
        else:
            _wi_filenames.validate_filenames_only([args.filename], inbox_dir)
            if not args.dry_run:
                _wi_sync.pull(private_notes)
            paths = resolve_editable_targets([args.filename], private_notes)
            path = paths[0]
        if args.cooldown_until is not None and _wi_entries.entry_state_of(path) == WI_STATE_PROCESSING:
            _outcome.report_failure(
                f"processingの項目は再処理抑制期限を変更できない: {path.name}",
                next_action="処理を終えてinboxまたはholdへ移してから指定する",
            )
            sys.exit(2)
        snapshot = path.read_bytes()
        original = _frontmatter.decode_entry_text(snapshot)
        editing_body = message is not None or args.cooldown_until is None
        if editing_body:
            _reject_agent_frozen_edit(path, message=message)
        normalized_target_repo = resolve_repo_id(args.target_repo) if args.target_repo is not None else None
        verify_target_repo_content(path, original, normalized_target_repo)
    original = _frontmatter.decode_entry_text(snapshot)
    tmp_path: pathlib.Path | None = None
    if message is None and args.cooldown_until is None:
        assert editor is not None
        tmp_path = _wi_cli_input.copy_to_tempfile(snapshot)
        # 時間上限なし: 対話型のエディターであり、ユーザーが終了させる。共有ロックは保持していない。
        editor_result = subprocess.run([editor, str(tmp_path)], check=False)
        if editor_result.returncode != 0:
            _outcome.report_failure(
                f"エディターが終了コード{editor_result.returncode}で終了したため編集を反映しない: {path.name}。"
                f"本文は保存していない。編集内容は{tmp_path}に残した",
                next_action=f"{tmp_path}の内容を確かめ、atk wi edit {path.name} --body-file {tmp_path}で再実行する",
            )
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
    if args.cooldown_until is not None:
        try:
            edited = _apply_cooldown_edit(edited, args.cooldown_until, path.name, getattr(args, "cooldown_reason", None))
        except WebInputError as error:
            _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
            sys.exit(1)
    is_uwi = _wi_entries.entry_type_of(path, original) == WI_TYPE_UWI
    if is_uwi and args.draft_base is not None:
        args.subparser.error("--draft-baseはAWIに指定してください。")

    def prepare_content(previous: str, updated: str) -> str:
        updated = invalidate_repo_bound_metadata(previous, updated)
        return _apply_edit_draft_basis(updated, args) if args.draft_base is not None else updated

    from agent_toolkit._atk.wi import merge_verification  # pylint: disable=import-outside-toplevel

    if (merge := merge_verification.merge_input(edited)) is not None and merge != merge_verification.merge_input(original):
        try:
            merge_verification.validate_input(merge)
        except ActionableError as error:
            _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
            sys.exit(1)
    if edited == original and not args.dry_run and args.draft_base is None:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        _outcome.report_success("差分なし（変更は無い）")
        if args.cooldown_until is not None:
            _print_cooldown_result(edited)
        return
    if message is None and _reject_agent_user_comment_change(original, edited):
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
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
            _check_edited_awi(edited, path.name)
            parsed_edited = _frontmatter.parse_frontmatter(edited)
            entry_type = parsed_edited[0].get("type") if parsed_edited is not None else None
            if parsed_edited is not None:
                metadata, body = parsed_edited
                if is_uwi and not _uwi_scan.is_uwi_answered(original):
                    question = body.rpartition(f"\n{_uwi.ANSWER_HEADING}")[0] or body
                    _uwi_body.require_question_grounds(
                        question, source=metadata.get("source"), question_type=metadata.get("question_type"), metadata=metadata
                    )
            _add_validation.warn_cause_analysis_format(
                edited, original=original, entry_type=entry_type if isinstance(entry_type, str) else WI_TYPE_AWI
            )
    except WebInputError as error:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        _outcome.report_failure(f"編集を拒否した: {error}", next_action=error.next_action)
        sys.exit(1)
    if args.dry_run:
        assert message is not None
        assert args.body_file is not None
        try:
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
        _add.report_dry_run_result("編集前の検証", path.name)
        if not is_uwi:
            _add.print_deferral_candidates([message], [str(pathlib.Path(args.body_file).expanduser().resolve())])
        return
    finalized_content: dict[str, str] = {}
    try:
        edit_entry_content(
            private_notes,
            state=_wi_entries.entry_state_of(path),
            filename=path.name,
            content=edited,
            target_repo=args.target_repo,
            expected_content=original,
            finalized_content=finalized_content,
            allow_terminal=_uwi_scan.is_report(original),
            check_request_body=editing_body,
            content_transformer=prepare_content,
        )
    except WebInputError as error:
        _outcome.report_failure(f"編集を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    except RuntimeError:
        if tmp_path is None:
            _outcome.report_failure(
                f"編集中に他プロセスが対象を変更した: {path.name}。指定した本文は反映していない",
                next_action="同じFILENAMEと--body-fileで再実行する",
            )
        else:
            _outcome.report_failure(
                f"編集中に他プロセスが対象を変更した: {path.name}。編集内容は{tmp_path}に残した",
                next_action=f"再度atk wi edit {path.name}を実行し、{tmp_path}の編集内容を反映し直す",
            )
        sys.exit(1)
    if tmp_path is not None:
        tmp_path.unlink(missing_ok=True)
    _outcome.report_success(f"編集を反映した: {path.name}")
    details = _add.read_saved_entry_details(
        path,
        expected_body=finalized_content["content"],
    )
    if editing_body:
        before = _frontmatter.parse_frontmatter(original)
        previous_commit = before[0].get("target_commit") if before is not None else None
        if previous_commit is not None and details.get("target_commit") is None:
            _outcome.report_info(
                f"宛先リポジトリか系統の変更で旧target_commit {previous_commit} を除いた。"
                "調べ直した基点を記録するには--draft-base BRANCH OIDを指定する"
            )
        _add.print_entry_details(details)
        if not is_uwi:
            _add.print_deferral_candidates(
                [message if message is not None else finalized_content["content"]],
                [str(pathlib.Path(args.body_file).expanduser().resolve()) if args.body_file is not None else path.name],
            )
    if args.cooldown_until is not None:
        _print_cooldown_result(finalized_content["content"])


def _with_submit_binding(content: str, request_id: str, filename: str) -> str:
    from agent_toolkit._atk.wi import submit as _submit  # pylint: disable=import-outside-toplevel

    parsed = _frontmatter.parse_frontmatter(content)
    if parsed is None:
        raise WebInputError(
            f"frontmatterが破損しているため受付との対応を付けられない: {filename}",
            next_action=f"atk wi show {filename}で本文を確かめる",
        )
    try:
        metadata = _submit.add_binding(parsed[0], request_id)
    except ValueError as error:
        raise WebInputError(
            f"受付との対応を付けられない: {error}",
            next_action="独立WI受付の投入セッションの中で、その受付のrequest_idと、受付と同じtarget_repoのWIを指定する",
        ) from error
    return content if metadata == parsed[0] else _frontmatter.serialize_frontmatter(metadata, parsed[1])


def _bind_submit_request(args: argparse.Namespace, private_notes: pathlib.Path, request_id: str) -> None:
    states = (*_constants.WI_EDITABLE_STATES, _constants.WI_STATE_ADOPTED, _constants.WI_STATE_REJECTED)
    with _wi_sync.repo_lock(private_notes):
        _wi_filenames.validate_filenames_only([args.filename], private_notes / WI_STATE_INBOX)
        _wi_sync.pull(private_notes)
        path = _resolve_state_targets([args.filename], private_notes, states, missing_is_conflict=False)[0]
        original = _frontmatter.decode_entry_text(path.read_bytes())
        normalized_target_repo = resolve_repo_id(args.target_repo) if args.target_repo is not None else None
        verify_target_repo_content(path, original, normalized_target_repo)
    try:
        updated = _with_submit_binding(original, request_id, path.name)
        if updated == original:
            _outcome.report_success(f"差分なし（対応は保存済み）: {path.name}")
            return
        edit_entry_content(
            private_notes,
            state=_wi_entries.entry_state_of(path),
            filename=path.name,
            content=updated,
            target_repo=args.target_repo,
            expected_content=original,
            allow_terminal=True,
            check_request_body=False,
        )
    except WebInputError as error:
        _outcome.report_failure(f"対応の付与を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    except RuntimeError:
        _outcome.report_failure(
            f"対応の付与中に他プロセスが対象を変更した: {path.name}",
            next_action="同じコマンドで再実行する",
        )
        sys.exit(1)
    _outcome.report_success(f"受付との対応を付けた（本文と状態は変えていない）: {path.name}")


def cmd_record_observation(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    details = _add.read_body_files([args.body_file])[0].strip()
    if (
        not details
        or _headings.contains_h2(details)
        or any(line.strip().startswith("- 再開区分:") for line in details.splitlines())
    ):
        raise WebInputError(
            "再開記録の詳細は空にできず、H2見出しと再開区分の行は指定できません",
            next_action="--body-fileには観測の詳細だけを記入する",
        )
    resume = _constants.OBSERVATION_ONLY_RESUME_LINE if args.resume == "needs-verify" else "- 再開区分: 再実装へ戻す"
    message = f"## {_constants.OBSERVATION_RESUME_HEADING}\n\n{resume}\n{details}"
    cmd_append(args, private_notes, message, observation=True)


def _duplicate_leading_h2(body: str, message: str) -> str | None:
    """追記の最初の行が本文の既存のH2（`## 処理結果`を除く）と同じ見出しなら、その見出しを返す。 pyfltr: allow-comment

    同じ見出しの節が2つあると、最後の節だけを読む照合（完成条件、逐語引用など）が前の節を照合の対象から外す。
    """
    first = next((line.strip() for line in message.splitlines() if line.strip()), "")
    if not first.startswith("## ") or first == "## 処理結果":
        return None
    name = first.removeprefix("## ").strip()
    text = (_frontmatter.parse_frontmatter(body) or ({}, body))[1]
    existing = {heading.strip() for _token, heading in _headings.parse_h2_headings(text)}
    return name if name in existing else None


def cmd_append(
    args: argparse.Namespace,
    private_notes: pathlib.Path,
    message: str,
    *,
    observation: bool = False,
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
    draft = message.encode("utf-8")
    entry_type = _wi_entries.entry_type_of(path, normalized)
    if not observation:
        _add_validation.reject_appended_placeholders(normalized, message, entry_type=entry_type)
        if entry_type == WI_TYPE_AWI and (duplicate := _duplicate_leading_h2(normalized, message)) is not None:
            _outcome.report_failure(
                f"追記を拒否した: 追記の見出し「## {duplicate}」は本文の既存の節と同じです: {path.name}",
                next_action=(
                    "既存の節への追加は`## 追記: <主題>`の見出しで追記するか、"
                    "その節を直した本文全体を`atk wi edit <ファイル名> --body-file <原稿>`で置き換える"
                ),
            )
            sys.exit(1)
    if observation:
        if entry_type != WI_TYPE_AWI:
            raise WebInputError("再開記録を更新できるのは未終了AWIだけです", next_action="未終了AWIを指定する")
        try:
            content = _observation_update.replacement(private_notes, path, snapshot, message)
        except _user_comment.UserCommentError as error:
            raise WebInputError(
                f"再開記録を更新できない: {path.name}（{error}）",
                next_action=_USER_COMMENT_BROKEN_NEXT_ACTION.format(name=path.name),
            ) from error
        insertion = draft
    elif entry_type == WI_TYPE_UWI:
        updated, inserted = _uwi_body.append_progress(original, message)
        content, insertion = updated.encode("utf-8"), inserted.encode("utf-8")
    elif is_agent_environment():
        try:
            before_user_comment, saved_user_comment = _user_comment.split_before_user_comment(original)
        except _user_comment.UserCommentError:
            _outcome.report_failure(
                _user_comment.AGENT_USER_COMMENT_EDIT_ERROR,
                next_action=_USER_COMMENT_BROKEN_NEXT_ACTION.format(name=path.name),
            )
            sys.exit(1)
        result_boundary = (
            b"" if _outside_fence_heading_offset(before_user_comment, "## 処理結果") is not None else "\n\n## 処理結果".encode()
        )
        if _message_starts_result_heading(message):
            result_boundary = b""
        insertion = result_boundary + b"\n\n" + draft + (b"\n\n" if saved_user_comment else b"")
        content = before_user_comment.encode("utf-8") + insertion + saved_user_comment.encode("utf-8")
    else:
        result_offset = _outside_fence_heading_offset(original, "## 処理結果")
        if result_offset is None:
            insertion = b"\n\n" + draft
            content = snapshot + insertion
        else:
            insertion = draft + b"\n\n"
            content = snapshot[:result_offset] + insertion + snapshot[result_offset:]
    if (request_id := getattr(args, "submit_binding", None)) is not None:
        try:
            content = _with_submit_binding(content.decode("utf-8"), request_id, path.name).encode("utf-8")
        except WebInputError as error:
            _outcome.report_failure(f"追記を拒否した: {error.reason}", next_action=error.next_action)
            sys.exit(1)
    finalized_content: dict[str, str] = {}
    try:
        append_entry_content(
            private_notes,
            state=_wi_entries.entry_state_of(path),
            filename=path.name,
            content=content,
            target_repo=args.target_repo,
            expected_content=snapshot,
            finalized_content=finalized_content,
            dry_run=dry_run,
        )
    except WebInputError as error:
        operation = "再開記録の更新" if observation else "追記"
        _outcome.report_failure(f"{operation}を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    except RuntimeError:
        _outcome.report_failure(
            f"{'再開記録の更新' if observation else '追記'}中に他プロセスが対象を変更した: "
            f"{path.name}。指定した本文は反映していない",
            next_action="本文を確認し、同じコマンドで再実行する",
        )
        sys.exit(1)
    if dry_run:
        print(f"追記原稿: {pathlib.Path(args.body_file).expanduser().resolve()}")
        print(f"挿入される追記本文（{path.name}）:")
        sys.stdout.write(insertion.decode("utf-8"))
        print("\n追記本文の終わり")
        _add.report_dry_run_result("追記前の検証", path.name)
        _add.print_deferral_candidates([finalized_content["content"]], [path.name], previous=original)
        return
    _outcome.report_success(f"{'再開記録を更新した' if observation else '追記を反映した'}: {path.name}")
    _add.read_saved_entry_details(
        path,
        expected_body=finalized_content["content"],
    )
    _add.print_deferral_candidates([finalized_content["content"]], [path.name], previous=original)
