from __future__ import annotations

import os
import pathlib
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk import plans_bundle as _plans_bundle
from agent_toolkit._atk import plans_checkout as _plans_checkout
from agent_toolkit._atk import plans_storage as _plans_storage
from agent_toolkit._atk import plans_wi_review
from agent_toolkit._atk.wi import background_sync as _background_sync
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._plan import bundle_kinds as _bundle_kinds
from agent_toolkit._plan import locations as _plan_file


class RecordCommit(TypedDict):
    plan_file: str
    paths: tuple[str, ...]
    message: str
    kind: Literal["ci-review", "list"]
    sync_code: NotRequired[int]


def commit_plan(
    private_notes: pathlib.Path,
    plan_file: str,
    *,
    home: pathlib.Path | str | None = None,
    lock_timeout: float | None = None,
    skip_push: bool = False,
) -> RecordCommit | plans_wi_review.ArchivedReview:
    """処理対象WI一覧（`dd-<名称>.md`）は新しく作らないが、以前のバージョンで作った一覧を使う途中のレーンが取り込みまで進める
    よう、CI対応の表と同じ手順で保存する。 pyfltr: allow-comment(判断の理由)
    """
    if _bundle_kinds.EXEC_REVIEW.matches(plan_file) and (
        wi_review := plans_wi_review.working_review(private_notes, plan_file, home)
    ):
        return plans_wi_review.archive_review(private_notes, *wi_review, skip_push=skip_push, lock_timeout=lock_timeout)
    directory, path, saved_input = _plan_file.locate_plan_input(plan_file, private_notes=private_notes, home=home)
    requested = _plans_bundle.validate_record_path(path.as_posix())
    if directory is not None and not saved_input and requested.parent != pathlib.Path():
        # 直下の同名の記録は別のものなので、名前だけで代わりに保存しない。 pyfltr: allow-comment(判断の理由)
        raise _wi_web_input.WebInputError(
            f"作業先の記録は直下に置いたものだけを保存できます: {plan_file}",
            next_action=f"同名のファイルがないことを確かめて{_plan_file.working_lists_root(home, directory)}の直下へ移し、"
            "その絶対パスで再実行する",
        )
    directory = _commit_directory(private_notes, home, requested, directory)
    kind: Literal["ci-review", "list"] = "ci-review" if _bundle_kinds.EXEC_REVIEW.matches(requested.name) else "list"
    checkout_record = _plans_checkout.read_checkout_record(requested, directory=directory, home=home)
    working = _plan_file.working_lists_root(home, directory) / requested.name
    working_files = _plans_bundle.member_files(working)
    relative, recorded = checkout_record if checkout_record is not None else (None, None)
    if relative is not None:
        if requested.parent not in (pathlib.Path(), relative.parent):
            raise _wi_web_input.WebInputError(
                f"指定した保存元と取得記録が一致しません: {requested}",
                next_action="取得した作業ファイルの絶対パスを指定してください",
            )
        if not os.path.lexists(working):
            _release(requested, working, directory)
            return {"plan_file": relative.as_posix(), "paths": (), "message": "", "kind": kind}
    if not working_files:
        raise _wi_web_input.WebInputError(
            f"指定した作業中の記録が見つかりません: {requested}",
            next_action=(
                "作業中の記録は`atk wi-processing-lists list`で確認し、絶対パスで指定し直す。"
                "保存済みの記録は`atk wi-processing-lists checkout <保存元の絶対パス>`で取得してから編集する"
            ),
        )
    if relative is None:
        relative = _new_relative(working, requested, kind)
    names = _plans_bundle.member_names(working.name)
    snapshots = _plans_storage.working_snapshots(working_files)
    contents = {source.name: snapshots[source][1] for source in working_files}
    with _atk_git_sync.repo_lock(private_notes, timeout=lock_timeout):
        saved = _plan_file.saved_plan_path(private_notes, directory, relative)
        saved_files = tuple(saved.with_name(name) for name in sorted(names))
        _atk_git_sync.ensure_not_rebasing(private_notes)
        _require_regular(private_notes, saved_files)
        saved_contents = {member.name: member.read_bytes() for member in saved_files if member.is_file()}
        if recorded is not None:
            _require_same_origin(
                private_notes,
                relative,
                directory,
                recorded={name: content for name, content in recorded.items() if name in names},
                working=contents,
                saved=saved_contents,
                working_main=working,
            )
        elif any(contents.get(name) != content for name, content in saved_contents.items()):
            raise _wi_web_input.WebInputError(
                _plans_bundle.SAVED_BUNDLE_CONFLICT_MESSAGE.format(destination=saved),
                next_action=_plans_bundle.SAVED_BUNDLE_CONFLICT_NEXT_ACTION,
            )
        saved.parent.mkdir(parents=True, exist_ok=True)
        present = tuple(member for member in saved_files if member.name in saved_contents)
        _plans_storage.update_saved_bundle(saved.parent, present, contents)
        relative_paths = tuple(
            _plans_bundle.as_relative_notes_path(member, private_notes)
            for member in saved_files
            if member.name in contents or member.name in saved_contents
        )
        subject = "CI review" if kind == "ci-review" else "plan"
        message = f"chore: update {subject} {working.stem}"
        _atk_git_sync.commit_and_push(private_notes, message, relative_paths, skip_push=True)
        _plans_storage.remove_checked_out_working_bundle(working_files, snapshots, pathlib.Path(working.name))
        _release(requested, working, directory)
    sync_code = _background_sync.finish_local_save(private_notes, 0, skip=skip_push)
    return {
        "plan_file": relative.as_posix(),
        "paths": relative_paths,
        "message": message,
        "kind": kind,
        "sync_code": sync_code,
    }


def _release(requested: pathlib.Path, working: pathlib.Path, directory: _plan_file.PlanDirectory) -> None:
    _plans_checkout.remove_checkout_record(requested, directory=directory)
    for kind in _bundle_kinds.ALL_KINDS:
        if not kind.stored:
            working.with_name(kind.name_for(working.stem)).unlink(missing_ok=True)


def _new_relative(working: pathlib.Path, requested: pathlib.Path, kind: Literal["ci-review", "list"]) -> pathlib.Path:
    if kind == "ci-review":
        return _plans_bundle.CI_REVIEW_DIRECTORY / working.name
    if requested.parent != pathlib.Path():
        return requested
    year, month, _day = _plans_storage.birth_date(working).split("/")
    try:
        return _plan_file.validate_list_path(f"{year}/{month}/{working.name}")
    except ValueError as error:
        record = working.with_name(_bundle_kinds.CREATED_RECORD.name_for(working.stem))
        raise _wi_web_input.WebInputError(
            f"保存年月{year}/{month}と一覧の名前の日{working.name[:2]}が実在する日付になりません",
            next_action=f'{record}へ{{"date": "YYYY-MM-DD"}}の形で正しい作成日を書いて再実行する',
        ) from error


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


def _require_regular(private_notes: pathlib.Path, saved_files: tuple[pathlib.Path, ...]) -> None:
    for saved_file in saved_files:
        if os.path.lexists(saved_file) and (saved_file.is_symlink() or not saved_file.is_file()):
            raise _wi_web_input.WebInputError(
                f"保存先の記録が通常ファイルではありません: {saved_file}",
                next_action=recover_from_failure(
                    component="記録の保存先",
                    evidence="診断と管理リポジトリの状態",
                    first_step=f"`git -C {private_notes} status`で保存先の状態を確認する",
                    retry="保存済みの内容を確認し、未反映の処理だけを再実行する",
                ),
            )


def _require_same_origin(
    private_notes: pathlib.Path,
    relative: pathlib.Path,
    directory: _plan_file.PlanDirectory,
    *,
    recorded: dict[str, bytes],
    working: dict[str, bytes],
    saved: dict[str, bytes],
    working_main: pathlib.Path,
) -> None:
    remote = (
        _plans_bundle.member_contents_at_ref(private_notes, relative, "@{u}", directory=directory)
        if _atk_git_sync.has_remote(private_notes)
        else saved
    )
    if saved in (recorded, working) and remote in (recorded, working):
        return
    differences = _plans_storage.checkout_conflict_differences(recorded, working, saved, remote)
    raise _wi_web_input.WebInputError(
        f"取得後に保存元の記録が変更されています: {relative}。"
        "取得時点・作業側・保存元の内容が一致しないため、どれを正とするかが確定するまで"
        f"保存も取得もできません。相違した対象は{differences}です。",
        next_action=(
            "次の順に実行してください。"
            f"`{working_main.parent}`の{'、'.join(sorted(working))}を作業先の外へ退避します。"
            f"`atk wi-processing-lists commit {working_main}`で取得記録だけを回収します。"
            "保存済みの記録を確認し、退避した内容を残す場合は別名の記録として保存します"
            f"（CI対応の表は{_plans_bundle.CI_REVIEW_TABLE_NAME_FORMAT}の書式で、別の短縮OIDを名前に使います）。"
        ),
    )
