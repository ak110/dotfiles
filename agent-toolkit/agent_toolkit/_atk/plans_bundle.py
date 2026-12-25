from __future__ import annotations

import contextlib
import os
import pathlib
import re
from collections.abc import Generator

from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._common.next_action import for_error, recover_from_failure
from agent_toolkit._git import command as _git_command
from agent_toolkit._plan import bundle_kinds as _bundle_kinds
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._review.table_inputs import CI_REVIEW_TABLE_NAME_FORMAT

CI_REVIEW_DIRECTORY = pathlib.Path("ci")

CI_REVIEW_NAME_RE = re.compile(rf"^ci-[0-9a-f]{{7,64}}{re.escape(_bundle_kinds.EXEC_REVIEW.suffix)}$")

SAVED_BUNDLE_CONFLICT_MESSAGE = "保存先に同名で内容の異なるファイルがあります: {destination}"

SAVED_BUNDLE_CONFLICT_NEXT_ACTION = (
    "保存済みの記録を正とする場合は作業側を退避し、作業側を残す場合は別名の記録として保存してください"
)

PLAN_PATH_NEXT_ACTION = _plan_file.PLAN_INPUT_NEXT_ACTION

UNPUSHED_NEXT_ACTION = (
    "コミットはローカルに残っている。`atk wi commit`でプッシュしてから、同じコマンドを再実行して到達を確認する"
)

REPORT_BUG_NEXT_ACTION = recover_from_failure(
    component="レビューの記録",
    evidence="診断と保存された記録のファイル",
    first_step="表示された保存元と保存先の状態を確認する",
    retry="先行操作の反映範囲を確認してから未処理分だけ再試行する",
)

READBACK_NEXT_ACTION = recover_from_failure(
    component="レビューの記録の読戻し",
    evidence="診断と保存先",
    first_step="保存先の空き容量と権限を確認する",
    retry="原因を除去し、保存状態を確認してから未処理分だけ再実行する",
)

CHANGED_DURING_SAVE_NEXT_ACTION = (
    "保存先への書き込みとコミットは完了している。"
    "作業ファイルの変更内容を確認し、反映する場合は同じ`atk wi-processing-lists commit`を再実行する"
)

LOCK_SUFFIX = ".lock"

WORKING_RESIDUE_SUFFIXES = (LOCK_SUFFIX, ".bak", ".tmp")


def validate_record_path(value: str, *, saved_only: bool = False) -> pathlib.Path:
    if not _bundle_kinds.EXEC_REVIEW.matches(value):
        relative = _plan_file.validate_list_path(value)
        if saved_only and relative.parent == pathlib.Path():
            raise _wi_web_input.WebInputError(f"保存済みの記録のパスではありません: {value}", next_action=PLAN_PATH_NEXT_ACTION)
        return relative
    relative = pathlib.Path(value)
    parents = (CI_REVIEW_DIRECTORY,) if saved_only else (pathlib.Path(), CI_REVIEW_DIRECTORY)
    if relative.parent not in parents or CI_REVIEW_NAME_RE.fullmatch(relative.name) is None:
        name_format = (parents[0] / CI_REVIEW_TABLE_NAME_FORMAT).as_posix()
        raise _wi_web_input.WebInputError(
            f"CI対応レビュー指摘管理表は{name_format}で指定してください",
            next_action=f"{name_format}の形式で指定し直す",
        )
    return relative


def member_names(main_name: str) -> tuple[str, ...]:
    if _bundle_kinds.EXEC_REVIEW.matches(main_name):
        return main_name, _bundle_kinds.sibling_name(main_name, _bundle_kinds.SIMILAR_REVIEW)
    stem = pathlib.Path(main_name).stem
    return main_name, *(kind.name_for(stem) for kind in _bundle_kinds.STORED_ATTACHMENTS)


def member_files(main: pathlib.Path) -> tuple[pathlib.Path, ...]:
    paths = tuple(main.with_name(name) for name in member_names(main.name))
    files = tuple(sorted(path for path in paths if path.is_file() and not path.is_symlink()))
    return files if main in files else ()


def excluded_path(path: pathlib.Path) -> bool:
    kind = _bundle_kinds.kind_of_name(path.name)
    return path.name.endswith(WORKING_RESIDUE_SUFFIXES) or (kind is not None and not kind.stored)


def remove_working_residue(working_main: pathlib.Path) -> None:
    prefix = f"{working_main.stem}."
    for path in working_main.parent.iterdir():
        if path.name.startswith(prefix) and path.name.endswith(WORKING_RESIDUE_SUFFIXES):
            path.unlink()


def as_relative_notes_path(path: pathlib.Path, private_notes: pathlib.Path) -> str:
    try:
        relative = path.resolve(strict=False).relative_to(private_notes.resolve(strict=False))
    except (OSError, ValueError) as error:
        raise _wi_web_input.WebInputError(
            f"private-notes外のパスをコミット対象にできません: {path}",
            next_action=for_error(error, known=REPORT_BUG_NEXT_ACTION),
        ) from error
    if any(part in ("", ".", "..") for part in relative.parts):
        raise _wi_web_input.WebInputError(
            f"コミット対象の相対パスが不正です: {path}",
            next_action=REPORT_BUG_NEXT_ACTION,
        )
    return relative.as_posix()


def member_contents_at_ref(
    private_notes: pathlib.Path, relative_main: pathlib.Path, ref: str, *, directory: _plan_file.PlanDirectory
) -> dict[str, bytes]:
    parent = pathlib.PurePosixPath(directory, relative_main.parent.as_posix())
    paths = [str(parent / name) for name in member_names(relative_main.name)]
    listed = _git_command.output(["--literal-pathspecs", "ls-tree", "-z", "--name-only", ref, "--", *paths], private_notes)
    contents: dict[str, bytes] = {}
    for path in filter(None, listed.split("\0")):
        shown = _git_command.run(["show", f"{ref}:{path}"], cwd=private_notes, check=True, capture_output=True, text=False)
        contents[pathlib.PurePosixPath(path).name] = shown.stdout
    return contents


def saved_source_directory(
    notes: pathlib.Path, relative: pathlib.Path, directory: _plan_file.PlanDirectory | None
) -> _plan_file.PlanDirectory:
    if directory is not None:
        return directory
    matches: list[_plan_file.PlanDirectory] = [
        candidate
        for candidate in _plan_file.PLAN_DIRECTORIES
        if os.path.lexists(_plan_file.saved_plans_root(notes, candidate) / relative)
    ]
    if len(matches) > 1:
        raise _wi_web_input.WebInputError(
            f"同名の保存済み記録があります: {relative}", next_action="保存元の絶対パスを指定してください"
        )
    return matches[0] if matches else _plan_file.NEW_PLANS_DIRECTORY


def write_exclusive_private_bytes(path: pathlib.Path, content: bytes) -> None:
    created = False
    try:
        with contextlib.ExitStack() as descriptors:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            descriptors.callback(os.close, descriptor)
            stream = os.fdopen(descriptor, "wb")
            descriptors.pop_all()
            with stream:
                stream.write(content)
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def copied_files(
    sources: tuple[pathlib.Path, ...], destinations: tuple[pathlib.Path, ...], *, reserved: tuple[pathlib.Path, ...] = ()
) -> Generator[tuple[dict[str, bytes], list[pathlib.Path]]]:
    for path in (*destinations, *reserved):
        if os.path.lexists(path):
            raise _wi_web_input.WebInputError(
                f"作業先に同名ファイルがあります: {path}",
                next_action="表示されたファイルを作業先の外へ退避してから再実行する",
            )
    snapshots = {source.name: source.read_bytes() for source in sources}
    destinations[0].parent.mkdir(parents=True, exist_ok=True)
    copied: list[pathlib.Path] = []
    try:
        for destination in destinations:
            write_exclusive_private_bytes(destination, snapshots[destination.name])
            copied.append(destination)
        yield snapshots, copied
    except Exception:
        for path in copied:
            path.unlink(missing_ok=True)
        raise
