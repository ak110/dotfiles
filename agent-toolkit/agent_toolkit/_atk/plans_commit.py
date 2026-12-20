from __future__ import annotations

import os
import pathlib
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk import plans_bundle as _plans_bundle
from agent_toolkit._atk import plans_checkout as _plans_checkout
from agent_toolkit._atk import plans_save_evidence as _save_evidence
from agent_toolkit._atk import plans_storage as _plans_storage
from agent_toolkit._atk import plans_wi_review
from agent_toolkit._atk.wi import background_sync as _background_sync
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._plan import bundle_kinds as _bundle_kinds
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._plan import owner_records as _owner_records
from agent_toolkit._review.table_inputs import CI_REVIEW_TABLE_NAME_FORMAT


def _plan_commit_input(
    private_notes: pathlib.Path, plan_file: str, home: pathlib.Path | str | None
) -> tuple[_plan_file.PlanDirectory | None, pathlib.Path, bool, bool]:
    directory, path, explicit_saved = _plan_file.locate_plan_input(plan_file, private_notes=private_notes, home=home)
    plan_file = path.as_posix()
    try:
        working_relative = _plan_file.validate_working_plan_relative_path(plan_file)
        return directory, working_relative, explicit_saved, True
    except ValueError as working_error:
        try:
            relative_main = _plan_file.validate_plan_relative_path(plan_file)
        except ValueError as saved_error:
            try:
                relative_main = _plan_file.validate_migrated_plan_relative_path(plan_file)
            except ValueError:
                raise _wi_web_input.web_input_error_from(
                    working_error, next_action=_plans_bundle.PLAN_PATH_NEXT_ACTION
                ) from saved_error
    return directory, relative_main, explicit_saved, False


def validate_commit_path(private_notes: pathlib.Path, value: str) -> None:
    if not _bundle_kinds.EXEC_REVIEW.matches(value):
        _plan_commit_input(private_notes, value, None)
        return
    if plans_wi_review.working_review(private_notes, value, None) is None:
        _ci_review_commit_input(private_notes, value, None)


def source_for_relative_commit(private_notes: pathlib.Path, filename: str) -> pathlib.Path:
    _, relative, _, working = _plan_commit_input(private_notes, filename, None)
    directory = _commit_directory(private_notes, None, relative, None)
    root = _plan_file.working_lists_root(None, directory)
    if working:
        return root / relative
    if _plans_checkout.read_checkout_record(relative, directory=directory) is not None:
        return root / relative.name
    return root / relative


class PlanCommit(TypedDict):
    plan_file: str
    paths: tuple[str, ...]
    message: str
    sync_code: NotRequired[int]
    cleanup_deferred: NotRequired[bool]


class CiReviewCommit(TypedDict):
    plan_file: str
    paths: tuple[str, ...]
    message: str
    kind: Literal["ci-review"]
    sync_code: NotRequired[int]


def commit_plan(
    private_notes: pathlib.Path,
    plan_file: str,
    *,
    home: pathlib.Path | str | None = None,
    lock_timeout: float | None = None,
    skip_push: bool = False,
) -> PlanCommit | CiReviewCommit | plans_wi_review.ArchivedReview:
    if _bundle_kinds.EXEC_REVIEW.matches(plan_file):
        if wi_review := plans_wi_review.working_review(private_notes, plan_file, home):
            return plans_wi_review.archive_review(private_notes, *wi_review, skip_push=skip_push, lock_timeout=lock_timeout)
        return commit_ci_review(
            private_notes,
            plan_file,
            home=home,
            lock_timeout=lock_timeout,
            skip_push=skip_push,
        )
    directory, relative_main, explicit_saved, is_working = _plan_commit_input(private_notes, plan_file, home)
    working_relative = relative_main if is_working else None
    requested_relative = working_relative or relative_main
    explicit_dated_work = directory is not None and not explicit_saved and working_relative is None
    directory = _commit_directory(private_notes, home, requested_relative, directory)
    working_root = _plan_file.working_lists_root(home, directory)
    checkout_record = (
        None
        if explicit_dated_work
        else _plans_checkout.read_checkout_record(requested_relative, directory=directory, home=home)
    )
    recorded_contents: dict[str, bytes] = {}
    if checkout_record is not None:
        relative_main, recorded_contents = checkout_record
        if working_relative is None and requested_relative != relative_main:
            raise _wi_web_input.WebInputError(
                f"指定した保存元と取得記録が一致しません: {requested_relative}",
                next_action="取得した作業ファイルの絶対パスを指定してください",
            )
        working_lookup_relative = pathlib.Path(relative_main.name)
    else:
        working_lookup_relative = requested_relative
    working_bundle = (
        ()
        if explicit_saved and checkout_record is None
        else _plans_bundle.working_plan_bundle(home, working_lookup_relative, directory=directory)
    )
    working_main = working_root / working_lookup_relative
    if explicit_dated_work and not working_bundle:
        raise _wi_web_input.WebInputError(
            f"指定した作業中の計画バンドルが見つかりません: {requested_relative}",
            next_action=_plans_bundle.PLAN_PATH_NEXT_ACTION,
        )
    if not explicit_saved and checkout_record is None and working_relative is None and not working_bundle:
        residue = (
            tuple(
                sorted(
                    path
                    for path in working_root.iterdir()
                    if (path.name == relative_main.name or path.name.startswith(f"{relative_main.stem}."))
                    and path.is_file()
                    and not path.is_symlink()
                    and not _plans_bundle.excluded_path(path)
                )
            )
            if working_root.is_dir()
            else ()
        )
        if residue:
            names = "、".join(path.name for path in residue)
            raise _wi_web_input.WebInputError(
                f"`{working_root}`に保存済みの処理対象WI一覧と同じstemのファイルが残っています: {names}。"
                "保存先へ反映していないため、この状態では保存を完了できません。",
                next_action=(
                    f"`{working_root}`にある{names}を作業先の外へ退避し、保存済みの一覧を正とするか、"
                    "退避した内容を別名の一覧として保存してください。"
                ),
            )
    if checkout_record is not None:
        if not working_bundle:
            _plans_checkout.remove_checkout_record(requested_relative, directory=directory)
            _owner_records.remove_owner_record(working_main)
            working_main.with_name(_bundle_kinds.CREATED_RECORD.name_for(working_main.stem)).unlink(missing_ok=True)
            return {"plan_file": relative_main.as_posix(), "paths": (), "message": ""}
    elif working_relative is not None and not working_bundle:
        raise _wi_web_input.WebInputError(
            f"指定した作業中の計画バンドルが見つかりません: {working_relative}",
            next_action=(
                "保存済みの場合は`atk wi-processing-lists checkout <保存元の絶対パス>`で取得してください。"
                "作業中の一覧は`atk wi-processing-lists list`で確認できます。"
            ),
        )
    if checkout_record is None and working_relative is not None and working_bundle:
        working_main = working_root / working_relative
        date = _plans_storage.birth_date(working_main).split("/")
        relative_main = pathlib.Path(date[0], date[1], working_relative.name)
        try:
            _plans_checkout.validate_saved_plan_relative_path(relative_main.as_posix())
        except _wi_web_input.WebInputError as error:
            record = working_main.with_name(_bundle_kinds.CREATED_RECORD.name_for(working_main.stem))
            raise _wi_web_input.WebInputError(
                f"保存年月{date[0]}/{date[1]}と計画名の日{working_relative.name[:2]}が実在する日付になりません",
                next_action=f"{record}のdateを正しい作成日（YYYY-MM-DD）へ直し、計画名の日も確認して再実行する",
            ) from error
    with _atk_git_sync.repo_lock(private_notes, timeout=lock_timeout):
        saved_main = _plan_file.saved_plans_root(private_notes, directory) / relative_main
        _atk_git_sync.ensure_not_rebasing(private_notes)
        snapshots: dict[pathlib.Path, tuple[tuple[int, int], bytes]] = {}
        if checkout_record is not None:
            saved_bundle = _plans_bundle.saved_plan_bundle(private_notes, relative_main, directory=directory)
            if not saved_bundle:
                raise _wi_web_input.WebInputError(
                    f"取得元の計画バンドルが見つかりません: {relative_main}",
                    next_action=(
                        f"`git -C {private_notes} log -- {directory}/{relative_main.as_posix()}`で"
                        "保存元の削除・移動を確認する。作業側の内容を残す場合は別名の一覧として保存する"
                    ),
                )
            saved_contents = _plans_storage.bundle_contents(saved_bundle)
            working_contents = _plans_storage.bundle_contents(working_bundle)
            remote_contents = (
                _plans_bundle.bundle_contents_at_ref(private_notes, relative_main, "@{u}", directory=directory)
                if _atk_git_sync.has_remote(private_notes)
                else saved_contents
            )
            recorded_current = _plans_bundle.current_bundle_contents(recorded_contents, relative_main.name)
            saved_current = _plans_bundle.current_bundle_contents(saved_contents, relative_main.name)
            remote_current = _plans_bundle.current_bundle_contents(remote_contents, relative_main.name)
            if saved_current not in (recorded_current, working_contents) or remote_current not in (
                recorded_current,
                working_contents,
            ):
                differences = _plans_storage.checkout_conflict_differences(
                    recorded_current,
                    working_contents,
                    saved_current,
                    remote_current,
                )
                bundle_names = "、".join(sorted(working_contents))
                raise _wi_web_input.WebInputError(
                    f"取得後に保存元の計画バンドルが変更されています: {relative_main}。"
                    "取得時点・作業側・保存元の内容が一致しないため、どれを正とするかが確定するまで"
                    f"保存も取得もできません。相違した対象は{differences}です。",
                    next_action=(
                        "次の順に実行してください。"
                        f"`{working_root}`の{bundle_names}を作業先の外へ退避します。"
                        f"`atk wi-processing-lists commit <取得先の絶対パス>`に {working_main} を指定すると、"
                        "作業バンドルが不在のため取得記録だけを回収します。"
                        "保存済みの一覧を確認し、退避した内容を残す場合は別名の一覧として保存します。"
                    ),
                )
            snapshots = _plans_storage.working_snapshots(working_bundle)
            if saved_current == recorded_current:
                legacy_contents = {name: content for name, content in saved_contents.items() if name not in saved_current}
                _plans_storage.update_saved_bundle(saved_main.parent, saved_bundle, legacy_contents | working_contents)
            bundle = _plans_bundle.plan_bundle(private_notes, relative_main, directory=directory)
        elif working_bundle:
            bundle, snapshots = _plans_storage.copy_working_bundle(
                private_notes, relative_main, working_bundle, directory=directory
            )
        else:
            bundle = _plans_bundle.plan_bundle(private_notes, relative_main, directory=directory)
        relative_paths = tuple(_plans_bundle.as_relative_notes_path(path, private_notes) for path in bundle)
        message = f"chore: update plan {_plans_storage.plan_display_name(relative_main)}"
        evidence_path = os.environ.get(_save_evidence.ENV)
        evidence = (
            _save_evidence.record(
                pathlib.Path(evidence_path),
                private_notes,
                directory,
                relative_main,
                bundle,
                working_bundle,
                working_main=working_main if working_bundle else None,
                checked_out=checkout_record is not None,
            )
            if evidence_path is not None
            else None
        )
        _atk_git_sync.commit_and_push(private_notes, message, relative_paths, skip_push=True)
        if evidence_path is not None and evidence is not None:
            _save_evidence.record_commit(pathlib.Path(evidence_path), evidence, private_notes)
        defer_cleanup = evidence_path is not None and os.environ.get(_save_evidence.DEFER_CLEANUP_ENV) == "1"
        if checkout_record is not None and not defer_cleanup:
            _plans_storage.remove_checked_out_working_bundle(working_bundle, snapshots, requested_relative)
            _plans_checkout.remove_checkout_record(requested_relative, directory=directory)
            _owner_records.remove_owner_record(working_main)
            working_main.with_name(_bundle_kinds.CREATED_RECORD.name_for(working_main.stem)).unlink(missing_ok=True)
        elif working_bundle and not defer_cleanup:
            _plans_storage.remove_finalized_working_bundle(working_bundle, snapshots, bundle, relative_main, working_root)
            _owner_records.remove_owner_record(working_main)
            working_main.with_name(_bundle_kinds.CREATED_RECORD.name_for(working_main.stem)).unlink(missing_ok=True)
    sync_code = _background_sync.finish_local_save(private_notes, 0, skip=skip_push)
    return {
        "plan_file": relative_main.as_posix(),
        "paths": relative_paths,
        "message": message,
        "sync_code": sync_code,
        "cleanup_deferred": defer_cleanup,
    }


def _commit_directory(
    private_notes: pathlib.Path,
    home: pathlib.Path | str | None,
    relative: pathlib.Path,
    directory: _plan_file.PlanDirectory | None,
) -> _plan_file.PlanDirectory:
    if directory is not None:
        return directory
    if relative.parent != pathlib.Path():
        return _plans_bundle.saved_source_directory(private_notes, relative, directory)
    candidates: list[_plan_file.PlanDirectory] = [
        candidate
        for candidate in _plan_file.PLAN_DIRECTORIES
        if os.path.lexists(_plan_file.working_lists_root(home, candidate) / relative)
        or os.path.lexists(_plans_checkout.checkout_record_root(relative, directory=candidate))
    ]
    if len(candidates) > 1:
        raise _wi_web_input.WebInputError(
            f"同名の作業中の記録があります: {relative}", next_action="作業ファイルの絶対パスを指定してください"
        )
    return candidates[0] if candidates else _plan_file.NEW_PLANS_DIRECTORY


def _ci_review_commit_input(
    private_notes: pathlib.Path, review_table: str, home: pathlib.Path | str | None
) -> tuple[_plan_file.PlanDirectory | None, pathlib.Path, pathlib.Path, bool]:
    directory, input_path, explicit_saved = _plan_file.locate_plan_input(review_table, private_notes=private_notes, home=home)
    review_table = input_path.as_posix()
    try:
        working_relative = _plans_checkout.validate_working_ci_review_relative_path(review_table)
        requested_relative = working_relative
    except _wi_web_input.WebInputError as working_error:
        try:
            saved_relative = _plans_checkout.validate_saved_ci_review_relative_path(review_table)
        except _wi_web_input.WebInputError as saved_error:
            raise working_error from saved_error
        requested_relative = saved_relative
        working_relative = pathlib.Path(saved_relative.name)
    return directory, requested_relative, working_relative, explicit_saved


def commit_ci_review(
    private_notes: pathlib.Path,
    review_table: str,
    *,
    home: pathlib.Path | str | None = None,
    lock_timeout: float | None = None,
    skip_push: bool = False,
) -> CiReviewCommit:
    directory, requested_relative, working_relative, explicit_saved = _ci_review_commit_input(private_notes, review_table, home)
    directory = _commit_directory(private_notes, home, requested_relative, directory)
    checkout_record = _plans_checkout.read_checkout_record(requested_relative, directory=directory, home=home)
    recorded_contents: dict[str, bytes] = {}
    relative = _plans_bundle.CI_REVIEW_DIRECTORY / working_relative.name
    if checkout_record is not None:
        relative, recorded_contents = checkout_record
    elif explicit_saved:
        raise _wi_web_input.WebInputError(
            f"指定したCI対応レビュー指摘管理表を取得していません: {requested_relative}",
            next_action="保存元の絶対パスで取得してから再実行してください",
        )
    working = _plan_file.working_lists_root(home, directory) / working_relative.name
    record_name = _bundle_kinds.sibling_name(working.name, _bundle_kinds.SIMILAR_REVIEW)
    if checkout_record is not None and not working.exists():
        _plans_checkout.remove_checkout_record(requested_relative, directory=directory)
        return {"plan_file": relative.as_posix(), "paths": (), "message": "", "kind": "ci-review"}
    if working.is_symlink() or not working.is_file():
        raise _wi_web_input.WebInputError(
            f"指定したCI対応レビュー指摘管理表が見つかりません: {working_relative}",
            next_action=(
                "作業中の表の絶対パスを確かめて指定し直す。"
                "保存済みの表は`atk wi-processing-lists checkout <保存元の絶対パス>`で取得してから編集する"
            ),
        )
    working_files = _plans_bundle.with_similar_review(working)
    snapshots = _plans_storage.working_snapshots(working_files)
    working_contents = {path.name: snapshots[path][1] for path in working_files}
    with _atk_git_sync.repo_lock(private_notes, timeout=lock_timeout):
        saved = _plan_file.saved_plan_path(private_notes, directory, relative)
        saved_files = (saved, saved.with_name(record_name))
        _atk_git_sync.ensure_not_rebasing(private_notes)
        for saved_file in saved_files:
            if saved_file.exists() and (saved_file.is_symlink() or not saved_file.is_file()):
                raise _wi_web_input.WebInputError(
                    f"保存先のCI対応レビュー指摘管理表が通常ファイルではありません: {saved_file}",
                    next_action=recover_from_failure(
                        component="計画の保存先",
                        evidence="診断と管理repoの状態",
                        first_step=f"`git -C {private_notes} status`で保存先の状態を確認する",
                        retry="保存済みの内容を確認し、未反映の処理だけを再実行する",
                    ),
                )
        saved_contents = {path.name: path.read_bytes() for path in saved_files if path.is_file()}
        if checkout_record is not None:
            remote_contents = (
                {
                    name: content
                    for path in (relative, relative.with_name(record_name))
                    for name, content in _plans_bundle.bundle_contents_at_ref(
                        private_notes, path, "@{u}", directory=directory
                    ).items()
                }
                if _atk_git_sync.has_remote(private_notes)
                else saved_contents
            )
            if saved_contents not in (recorded_contents, working_contents) or remote_contents not in (
                recorded_contents,
                working_contents,
            ):
                differences = _plans_storage.checkout_conflict_differences(
                    recorded_contents,
                    working_contents,
                    saved_contents,
                    remote_contents,
                )
                raise _wi_web_input.WebInputError(
                    f"取得後に保存元のCI対応レビュー指摘管理表が変更されています: {relative}。"
                    "取得時点・作業側・保存元の内容が一致しないため、どれを正とするかが確定するまで"
                    f"保存も取得もできません。相違した対象は{differences}です。",
                    next_action=(
                        "次の順に実行してください。"
                        f"`{working}`を作業先の外へ退避します。"
                        f"`atk wi-processing-lists commit <取得先の絶対パス>`に {working} を指定して取得記録だけを回収します。"
                        "保存済みの表を確認し、退避した内容を残す場合は、"
                        f"{CI_REVIEW_TABLE_NAME_FORMAT}の書式で別の短縮OIDを名前に持つ表として保存します。"
                    ),
                )
        elif saved_contents and saved_contents != working_contents:
            raise _wi_web_input.WebInputError(
                _plans_bundle.SAVED_BUNDLE_CONFLICT_MESSAGE.format(destination=saved),
                next_action=_plans_bundle.SAVED_BUNDLE_CONFLICT_NEXT_ACTION,
            )
        if saved_contents != working_contents:
            saved.parent.mkdir(parents=True, exist_ok=True)
            for saved_file in saved_files:
                content = working_contents.get(saved_file.name)
                if content is None:
                    saved_file.unlink(missing_ok=True)
                elif saved_file.name in saved_contents:
                    saved_file.write_bytes(content)
                else:
                    _plans_bundle.write_exclusive_private_bytes(saved_file, content)
        for saved_file in saved_files:
            if saved_file.name in working_contents and saved_file.read_bytes() != working_contents[saved_file.name]:
                raise _wi_web_input.WebInputError(
                    f"保存したCI対応レビュー指摘管理表の読戻し内容が一致しません: {saved_file}",
                    next_action=_plans_bundle.READBACK_NEXT_ACTION,
                )
        relative_paths = tuple(
            _plans_bundle.as_relative_notes_path(path, private_notes)
            for path in saved_files
            if path.name in working_contents or path.name in saved_contents
        )
        message = f"chore: update CI review {working.stem}"
        _atk_git_sync.commit_and_push(private_notes, message, relative_paths, skip_push=True)
        _plans_storage.remove_checked_out_working_bundle(working_files, snapshots, working_relative)
        if checkout_record is not None:
            _plans_checkout.remove_checkout_record(requested_relative, directory=directory)
    sync_code = _background_sync.finish_local_save(private_notes, 0, skip=skip_push)
    return {
        "plan_file": relative.as_posix(),
        "paths": relative_paths,
        "message": message,
        "kind": "ci-review",
        "sync_code": sync_code,
    }
