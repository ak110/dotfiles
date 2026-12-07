from __future__ import annotations

import json
import os
import pathlib

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk import plans_bundle as _plans_bundle
from agent_toolkit._atk import plans_wi_review
from agent_toolkit._atk.help_workflow import CI_REVIEW_TABLE_NAME_FORMAT
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._plan import bundle_kinds as _bundle_kinds
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._plan import owner_records as _owner_records


def checkout_record_root(
    relative_main: pathlib.Path, *, directory: _plan_file.PlanDirectory = _plan_file.NEW_PLANS_DIRECTORY
) -> pathlib.Path:
    root = _state_paths.state_dir() / "plan-checkouts"
    # 従来の取得記録の場所も読み取る。 pyfltr: allow-comment
    if directory == _plan_file.WI_PROCESSING_LISTS_DIRECTORY:
        root /= directory
    return root / relative_main.stem


def validate_saved_plan_relative_path(plan_file: str) -> pathlib.Path:
    try:
        return _plan_file.validate_plan_relative_path(plan_file)
    except ValueError as canonical_error:
        try:
            return _plan_file.validate_migrated_plan_relative_path(plan_file)
        except ValueError as migrated_error:
            raise _wi_web_input.web_input_error_from(
                canonical_error, next_action=_plans_bundle.PLAN_PATH_NEXT_ACTION
            ) from migrated_error


def validate_working_ci_review_relative_path(review_table: str) -> pathlib.Path:
    """`~/.claude/plans`直下のCI対応レビュー指摘管理表名を返す。"""
    next_action = f"{CI_REVIEW_TABLE_NAME_FORMAT}の形式で指定し直す"
    if "\0" in review_table or "\\" in review_table or "$(" in review_table:
        raise _wi_web_input.WebInputError("CI対応レビュー指摘管理表のパスが不正です", next_action=next_action)
    relative = pathlib.Path(review_table)
    if relative.parent != pathlib.Path() or _plans_bundle.CI_REVIEW_NAME_RE.fullmatch(relative.name) is None:
        raise _wi_web_input.WebInputError(
            f"CI対応レビュー指摘管理表は{CI_REVIEW_TABLE_NAME_FORMAT}で指定してください",
            next_action=next_action,
        )
    return relative


def validate_saved_ci_review_relative_path(review_table: str) -> pathlib.Path:
    next_action = f"ci/{CI_REVIEW_TABLE_NAME_FORMAT}の形式で指定し直す"
    if "\0" in review_table or "\\" in review_table or "$(" in review_table:
        raise _wi_web_input.WebInputError("CI対応レビュー指摘管理表のパスが不正です", next_action=next_action)
    relative = pathlib.Path(review_table)
    if relative.parent != _plans_bundle.CI_REVIEW_DIRECTORY or _plans_bundle.CI_REVIEW_NAME_RE.fullmatch(relative.name) is None:
        raise _wi_web_input.WebInputError(
            f"保存済みのCI対応レビュー指摘管理表はci/{CI_REVIEW_TABLE_NAME_FORMAT}で指定してください",
            next_action=next_action,
        )
    return relative


def validate_saved_checkout_relative_path(path: str) -> pathlib.Path:
    if _bundle_kinds.EXEC_REVIEW.matches(path):
        return validate_saved_ci_review_relative_path(path)
    return validate_saved_plan_relative_path(path)


def read_checkout_record(
    relative_main: pathlib.Path,
    *,
    directory: _plan_file.PlanDirectory = _plan_file.NEW_PLANS_DIRECTORY,
    home: pathlib.Path | str | None = None,
) -> tuple[pathlib.Path, dict[str, bytes]] | None:
    root = checkout_record_root(relative_main, directory=directory)
    if not root.exists():
        return None

    working_root = _plan_file.working_lists_root(home, directory)
    next_action = (
        f"`{working_root}`の該当バンドルを作業先の外へ退避してから取得記録{root}を削除し、"
        f"`atk wi-processing-lists checkout <private-notes/{directory}/を含む保存元の絶対パス>`で再取得する"
    )
    if root.is_symlink() or not root.is_dir():
        raise _wi_web_input.WebInputError(f"計画の取得記録が不正です: {root}", next_action=next_action)
    try:
        raw_metadata = json.loads((root / "meta.json").read_text(encoding="utf-8"))
        recorded_relative = validate_saved_checkout_relative_path(raw_metadata["relative_main"])
    except (OSError, KeyError, TypeError, _wi_web_input.WebInputError, json.JSONDecodeError) as error:
        raise _wi_web_input.WebInputError(f"計画の取得記録を読み取れません: {root}", next_action=next_action) from error
    if recorded_relative.stem != relative_main.stem:
        raise _wi_web_input.WebInputError(f"計画の取得記録とstemが一致しません: {root}", next_action=next_action)
    files_root = root / "files"
    if files_root.is_symlink() or not files_root.is_dir():
        raise _wi_web_input.WebInputError(f"計画の取得記録にファイルsnapshotがありません: {root}", next_action=next_action)
    snapshots: dict[str, bytes] = {}
    for path in files_root.iterdir():
        if path.is_symlink() or not path.is_file() or _plans_bundle.excluded_path(path):
            raise _wi_web_input.WebInputError(f"計画の取得記録に不正なファイルがあります: {path}", next_action=next_action)
        snapshots[path.name] = path.read_bytes()
    if recorded_relative.name not in snapshots:
        raise _wi_web_input.WebInputError(f"計画の取得記録にメイン計画がありません: {root}", next_action=next_action)
    return recorded_relative, snapshots


def remove_checkout_record(
    relative_main: pathlib.Path, *, directory: _plan_file.PlanDirectory = _plan_file.NEW_PLANS_DIRECTORY
) -> None:
    root = checkout_record_root(relative_main, directory=directory)
    if not root.exists():
        return
    files_root = root / "files"
    if files_root.is_dir() and not files_root.is_symlink():
        for path in files_root.iterdir():
            if path.is_file() and not path.is_symlink():
                path.unlink()
        files_root.rmdir()
    metadata = root / "meta.json"
    if metadata.is_file() and not metadata.is_symlink():
        metadata.unlink()
    root.rmdir()


def write_checkout_record(
    relative_main: pathlib.Path,
    snapshots: dict[str, bytes],
    *,
    duplicate_error: _wi_web_input.WebInputError,
    directory: _plan_file.PlanDirectory = _plan_file.NEW_PLANS_DIRECTORY,
) -> None:
    """取得元と取得時点のbytesをcheckout記録へ排他的に保存する。"""
    root = checkout_record_root(relative_main, directory=directory)
    try:
        root.mkdir(parents=True, exist_ok=False)
    except FileExistsError as error:
        raise duplicate_error from error
    try:
        files_root = root / "files"
        files_root.mkdir()
        (root / "meta.json").write_text(
            json.dumps({"relative_main": relative_main.as_posix()}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        for name, content in snapshots.items():
            (files_root / name).write_bytes(content)
    except Exception:
        remove_checkout_record(relative_main, directory=directory)
        raise


def checkout_plan(
    private_notes: pathlib.Path,
    plan_file: str,
    *,
    home: pathlib.Path | str | None = None,
) -> tuple[pathlib.Path, ...]:
    if _bundle_kinds.EXEC_REVIEW.matches(plan_file):
        directory, relative, _saved = _plan_file.locate_plan_input(plan_file, private_notes=private_notes, saved_only=True)
        if plans_wi_review.saved_wi_review(relative):
            return plans_wi_review.checkout_wi_review(private_notes, relative, home, directory=directory)
        return checkout_ci_review(private_notes, plan_file, home=home)
    directory, path, _saved = _plan_file.locate_plan_input(plan_file, private_notes=private_notes, saved_only=True)
    relative_main = validate_saved_plan_relative_path(path.as_posix())
    with _atk_git_sync.repo_lock(private_notes):
        if _atk_git_sync.has_remote(private_notes):
            _atk_git_sync.push_pending_commits(private_notes)
            _atk_git_sync.pull(private_notes)
        directory = _plans_bundle.saved_source_directory(private_notes, relative_main, directory)
        working_root = _plan_file.working_lists_root(home, directory)
        working_main = working_root / relative_main.name
        duplicate_error = _wi_web_input.WebInputError(
            f"同じ処理対象WI一覧を取得済みです: {relative_main}",
            next_action=(
                "作業先に一覧と付属記録があれば、そのまま使ってください。"
                "無い場合は、`atk wi-processing-lists commit <取得先の絶対パス>`に"
                f" {working_main} を指定して取得記録を回収してください。"
            ),
        )
        if checkout_record_root(relative_main, directory=directory).exists():
            raise duplicate_error
        saved_bundle = _plans_bundle.saved_plan_bundle(private_notes, relative_main, directory=directory)
        if not saved_bundle:
            raise _wi_web_input.WebInputError(
                f"指定したメイン計画が見つかりません: {relative_main}",
                next_action=_plans_bundle.PLAN_PATH_NEXT_ACTION,
            )
        destinations = tuple(working_root / path.name for path in saved_bundle)
        created_record = working_main.with_name(_bundle_kinds.CREATED_RECORD.name_for(working_main.stem))
        conflicts = tuple(path for path in (*destinations, created_record) if path.exists() or path.is_symlink())
        if conflicts:
            raise _wi_web_input.WebInputError(
                f"作業先に同名ファイルがあります: {conflicts[0]}",
                next_action="表示されたファイルを作業先の外へ退避してから再実行する",
            )
        snapshots = {path.name: path.read_bytes() for path in saved_bundle}
        working_root.mkdir(parents=True, exist_ok=True)
        copied: list[pathlib.Path] = []
        try:
            for destination in destinations:
                descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                copied.append(destination)
                with os.fdopen(descriptor, "wb") as output:
                    output.write(snapshots[destination.name])
            with created_record.open("x", encoding="utf-8") as output:
                copied.append(created_record)
                date = f"{relative_main.parts[0]}-{relative_main.parts[1]}-{relative_main.name[:2]}"
                output.write(json.dumps({"date": date}) + "\n")
            write_checkout_record(relative_main, snapshots, duplicate_error=duplicate_error, directory=directory)
        except Exception:
            for path in copied:
                path.unlink(missing_ok=True)
            raise
        _owner_records.record_plan_owner(working_main)
        return destinations


def checkout_ci_review(
    private_notes: pathlib.Path,
    review_table: str,
    *,
    home: pathlib.Path | str | None = None,
) -> tuple[pathlib.Path, ...]:
    """保存済みのCI対応レビュー指摘管理表を`~/.claude/plans`へ取得する。"""
    directory, path, _saved = _plan_file.locate_plan_input(review_table, private_notes=private_notes, saved_only=True)
    relative = validate_saved_ci_review_relative_path(path.as_posix())
    with _atk_git_sync.repo_lock(private_notes):
        if _atk_git_sync.has_remote(private_notes):
            _atk_git_sync.push_pending_commits(private_notes)
            _atk_git_sync.pull(private_notes)
        directory = _plans_bundle.saved_source_directory(private_notes, relative, directory)
        working = _plan_file.working_lists_root(home, directory) / relative.name
        duplicate_error = _wi_web_input.WebInputError(
            f"同じCI対応レビュー指摘管理表を取得済みです: {relative}",
            next_action=(
                "作業先にその表がある場合は、それが取得結果です。"
                f"無い場合は`atk wi-processing-lists commit {working}`で取得記録を回収してください。"
            ),
        )
        if checkout_record_root(relative, directory=directory).exists():
            raise duplicate_error
        saved = _plan_file.saved_plan_path(private_notes, directory, relative)
        if saved.is_symlink() or not saved.is_file():
            raise _wi_web_input.WebInputError(
                f"指定したCI対応レビュー指摘管理表が見つかりません: {relative}",
                next_action="保存したCI対応レビュー指摘管理表の絶対パスか、保存先からの相対パスを指定する",
            )
        sources = _plans_bundle.with_similar_review(saved)
        destinations = tuple(working.with_name(source.name) for source in sources)
        conflicts = tuple(path for path in destinations if os.path.lexists(path))
        if conflicts:
            raise _wi_web_input.WebInputError(
                f"作業先に同名ファイルがあります: {conflicts[0]}",
                next_action="表示されたファイルを作業先の外へ退避してから再実行する",
            )
        snapshots = {source.name: source.read_bytes() for source in sources}
        working.parent.mkdir(parents=True, exist_ok=True)
        copied: list[pathlib.Path] = []
        try:
            for destination in destinations:
                descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                copied.append(destination)
                with os.fdopen(descriptor, "wb") as output:
                    output.write(snapshots[destination.name])
            write_checkout_record(relative, snapshots, duplicate_error=duplicate_error, directory=directory)
        except Exception:
            for path in copied:
                path.unlink(missing_ok=True)
            raise
        return destinations
