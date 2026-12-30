from __future__ import annotations

import contextlib
import json
import pathlib
import re
import shutil
import uuid

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk import plans_bundle as _plans_bundle
from agent_toolkit._atk import plans_wi_review
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._common import host_homes
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._plan import locations as _plan_file

_RETIRED = re.compile(r"\.retired-[0-9a-f]{32}")


def checkout_record_root(
    relative_main: pathlib.Path, *, directory: _plan_file.PlanDirectory = _plan_file.NEW_PLANS_DIRECTORY
) -> pathlib.Path:
    root = _state_paths.state_dir() / "plan-checkouts"
    if directory == _plan_file.WI_PROCESSING_LISTS_DIRECTORY:
        root /= directory
    return root / relative_main.stem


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
        f"`{working_root}`の該当する記録を作業先の外へ退避してから取得記録{root}を削除し、"
        f"`atk review-records checkout <private-notes/{directory}/を含む保存元の絶対パス>`で再取得する"
    )
    if root.is_symlink() or not root.is_dir():
        raise _wi_web_input.WebInputError(f"取得記録が不正です: {root}", next_action=next_action)
    unreadable = _wi_web_input.WebInputError(f"取得記録を読み取れません: {root}", next_action=next_action)
    try:
        text = (root / "meta.json").read_text(encoding="utf-8")
    except OSError as error:
        raise unreadable from error
    try:
        recorded_relative = _plans_bundle.validate_record_path(json.loads(text)["relative_main"], saved_only=True)
    except (KeyError, TypeError, ValueError) as error:
        raise unreadable from error
    if recorded_relative.stem != relative_main.stem:
        raise _wi_web_input.WebInputError(f"取得記録とstemが一致しません: {root}", next_action=next_action)
    files_root = root / "files"
    if files_root.is_symlink() or not files_root.is_dir():
        raise _wi_web_input.WebInputError(f"取得記録にファイルスナップショットがありません: {root}", next_action=next_action)
    snapshots: dict[str, bytes] = {}
    for path in files_root.iterdir():
        if path.is_symlink() or not path.is_file() or _plans_bundle.excluded_path(path):
            raise _wi_web_input.WebInputError(f"取得記録に不正なファイルがあります: {path}", next_action=next_action)
        snapshots[path.name] = path.read_bytes()
    if recorded_relative.name not in snapshots:
        raise _wi_web_input.WebInputError(f"取得記録に取得した記録がありません: {root}", next_action=next_action)
    return recorded_relative, snapshots


def remove_checkout_record(
    relative_main: pathlib.Path, *, directory: _plan_file.PlanDirectory = _plan_file.NEW_PLANS_DIRECTORY
) -> None:
    """一部だけ消えた記録は再取得も保存もできないため、先に名前を変えて切り離す。消し残しは次の掃引が消す。
    pyfltr: allow-comment(判断の理由)
    """
    root = checkout_record_root(relative_main, directory=directory)
    if not root.exists():
        return
    retired = root.rename(root.with_name(f".retired-{uuid.uuid4().hex}"))
    shutil.rmtree(retired, ignore_errors=True)


def write_checkout_record(
    relative_main: pathlib.Path,
    snapshots: dict[str, bytes],
    *,
    duplicate_error: _wi_web_input.WebInputError,
    working: pathlib.Path,
    private_notes: pathlib.Path,
    directory: _plan_file.PlanDirectory = _plan_file.NEW_PLANS_DIRECTORY,
) -> None:
    root = checkout_record_root(relative_main, directory=directory)
    try:
        root.mkdir(parents=True, exist_ok=False)
    except FileExistsError as error:
        raise duplicate_error from error
    try:
        files_root = root / "files"
        files_root.mkdir()
        (root / "meta.json").write_text(
            json.dumps(
                {
                    "relative_main": relative_main.as_posix(),
                    "working": str(working.absolute()),
                    "private_notes": str(private_notes.resolve()),
                },
                ensure_ascii=False,
            )
            + "\n",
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
    directory, path, _saved = _plan_file.locate_plan_input(plan_file, private_notes=private_notes, saved_only=True)
    if plans_wi_review.saved_wi_review(path):
        return plans_wi_review.checkout_wi_review(private_notes, path, home, directory=directory)
    relative = _plans_bundle.validate_record_path(path.as_posix(), saved_only=True)
    with _atk_git_sync.repo_lock(private_notes):
        with _atk_git_sync.continue_undecided():
            if _atk_git_sync.sharing_target(private_notes) is not None:
                _atk_git_sync.push_pending_commits(private_notes)
                _atk_git_sync.pull(private_notes)
        directory = _plans_bundle.saved_source_directory(private_notes, relative, directory)
        working = _plan_file.working_lists_root(home, directory) / relative.name
        duplicate_error = _wi_web_input.WebInputError(
            f"同じ記録を取得済みです: {relative}",
            next_action=(
                "作業先にその記録があれば、それが取得結果です。"
                f"無い場合は`atk review-records commit {working}`で取得記録を回収してください。"
            ),
        )
        if checkout_record_root(relative, directory=directory).exists():
            raise duplicate_error
        sources = _plans_bundle.member_files(_plan_file.saved_plan_path(private_notes, directory, relative))
        if not sources:
            raise _wi_web_input.WebInputError(
                f"指定した保存済みの記録が見つかりません: {relative}", next_action=_plans_bundle.PLAN_PATH_NEXT_ACTION
            )
        destinations = tuple(working.with_name(source.name) for source in sources)
        with _plans_bundle.copied_files(sources, destinations) as (snapshots, _copied):
            write_checkout_record(
                relative,
                snapshots,
                working=working,
                private_notes=private_notes,
                duplicate_error=duplicate_error,
                directory=directory,
            )
        return destinations


def sweep_checkouts(cutoff: float) -> None:
    base = _state_paths.state_dir() / "plan-checkouts"
    if not base.is_dir() or base.is_symlink() or base.is_junction():
        return
    notes = _plan_file.private_notes_root().resolve()
    with _atk_git_sync.repo_lock(notes, timeout=0):
        for directory in _plan_file.PLAN_DIRECTORIES:
            parent = base if directory == _plan_file.NEW_PLANS_DIRECTORY else base / directory
            if parent.is_symlink() or parent.is_junction() or not parent.is_dir():
                continue
            for root in parent.iterdir():
                if root.name == _plan_file.WI_PROCESSING_LISTS_DIRECTORY:
                    continue
                if _RETIRED.fullmatch(root.name):
                    shutil.rmtree(root, ignore_errors=True)
                    continue
                with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
                    _retire_checkout(root, directory, notes, cutoff)


def _retire_checkout(root: pathlib.Path, directory: _plan_file.PlanDirectory, notes: pathlib.Path, cutoff: float) -> None:
    if root.is_symlink() or root.is_junction() or not root.is_dir() or root.stat().st_mtime >= cutoff:
        return
    metadata = root / "meta.json"
    files = root / "files"
    if metadata.is_symlink() or files.is_symlink() or files.is_junction():
        return
    if not metadata.is_file():
        return
    data = json.loads(metadata.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("relative_main"), str):
        return
    relative = _plans_bundle.validate_record_path(data["relative_main"], saved_only=True)
    working = pathlib.Path(data["working"])
    if data["private_notes"] != str(notes) or not working.is_absolute() or working.name != relative.name:
        return
    if root != checkout_record_root(relative, directory=directory) or working.parent.name != directory:
        return
    if set(root.iterdir()) - {metadata, files} or metadata.stat().st_mtime >= cutoff:
        return
    names = set(_plans_bundle.member_names(relative.name))
    if not working.parent.is_dir():
        return
    if files.exists() and (
        files.stat().st_mtime >= cutoff
        or any(
            item.name not in names or item.is_symlink() or not item.is_file() or item.stat().st_mtime >= cutoff
            for item in files.iterdir()
        )
    ):
        return
    for location in {
        working.parent,
        _plan_file.working_lists_root(None, directory),
        host_homes.claude_config_dir({}) / directory,
    }:
        for name in names:
            try:
                (location / name).lstat()
            except FileNotFoundError:
                continue
            return
    remove_checkout_record(relative, directory=directory)
