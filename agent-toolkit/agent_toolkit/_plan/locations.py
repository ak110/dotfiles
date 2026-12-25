from __future__ import annotations

import datetime
import glob
import json
import pathlib
import re
import subprocess
from typing import Literal

from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._plan import bundle_kinds as _bundle_kinds

PORTABLE_PLAN_PREFIX = "$(atk config get private_notes)/"

NEW_PLANS_DIRECTORY: Literal["plans"] = "plans"

WI_PROCESSING_LISTS_DIRECTORY: Literal["wi-processing-lists"] = "wi-processing-lists"
type PlanDirectory = Literal["plans", "wi-processing-lists"]
PLAN_DIRECTORIES: tuple[PlanDirectory, ...] = (NEW_PLANS_DIRECTORY, WI_PROCESSING_LISTS_DIRECTORY)

_UNRESOLVED_PRIVATE_NOTES_DIRNAME = ".plans-viewer-private-notes-unresolved"


_MAIN_CANDIDATE_KINDS = (_bundle_kinds.MAIN, _bundle_kinds.HANDOFF)
_FORBIDDEN_NAME_CHARACTERS = set('/\\:*?"<>|')
_LIST_NAME_RE = re.compile(r"(?P<day>[0-9]{2})-.+\.md\Z")
_LIST_PATH_NEXT_ACTION = "作業先のファイル名（dd-<名称>.md）か、保存先からの相対パス（yyyy/MM/dd-<名称>.md）で指定し直す"
PLAN_INPUT_NEXT_ACTION = (
    "作業先（既定は`~/.claude/plans`）か保存先（既定は`~/private-notes/plans`）にある記録を絶対パスで指定する。"
    "作業先に残る記録は`atk wi-processing-lists list`で確認できる"
)


def private_notes_root(
    private_notes: pathlib.Path | str | None = None,
    *,
    home: pathlib.Path | str | None = None,
) -> pathlib.Path:
    if private_notes is not None:
        return pathlib.Path(private_notes).expanduser()
    return _private_notes.default_private_notes(pathlib.Path(home).expanduser() if home is not None else None)


def working_plans_root(home: pathlib.Path | str | None = None) -> pathlib.Path:
    home_path = pathlib.Path(home).expanduser() if home is not None else None
    return _host_homes.claude_config_dir(home=home_path) / "plans"


def unresolved_private_notes_plans_root(home: pathlib.Path | str | None = None) -> pathlib.Path:
    home_path = pathlib.Path(home).expanduser() if home is not None else None
    return _host_homes.claude_config_dir(home=home_path) / _UNRESOLVED_PRIVATE_NOTES_DIRNAME


def _resolve(path: pathlib.Path) -> pathlib.Path:
    return path.expanduser().resolve(strict=False)


def saved_plans_root(private_notes: pathlib.Path, directory: PlanDirectory) -> pathlib.Path:
    root = private_notes / directory
    if directory == WI_PROCESSING_LISTS_DIRECTORY and root.is_symlink():
        raise ActionableError("処理対象WI一覧の保存先がシンボリックリンクです", next_action=PLAN_INPUT_NEXT_ACTION)
    return root


def saved_plan_path(private_notes: pathlib.Path, directory: PlanDirectory, relative: pathlib.Path) -> pathlib.Path:
    root = saved_plans_root(private_notes, directory)
    candidate = root / relative
    if not _resolve(candidate.parent).is_relative_to(_resolve(root)):
        raise ActionableError("保存先が許可されたディレクトリの外を指しています", next_action=PLAN_INPUT_NEXT_ACTION)
    return candidate


def working_lists_root(home: pathlib.Path | str | None, directory: PlanDirectory) -> pathlib.Path:
    root = working_plans_root(home).with_name(directory)
    if directory == WI_PROCESSING_LISTS_DIRECTORY and root.is_symlink():
        raise ActionableError("処理対象WI一覧の作業先がシンボリックリンクです", next_action=PLAN_INPUT_NEXT_ACTION)
    return root


def locate_plan_input(
    value: pathlib.Path | str,
    *,
    private_notes: pathlib.Path,
    home: pathlib.Path | str | None = None,
    saved_only: bool = False,
) -> tuple[PlanDirectory | None, pathlib.Path, bool]:
    path = pathlib.Path(value).expanduser()
    if not path.is_absolute():
        return None, path, False
    for directory in PLAN_DIRECTORIES:
        roots = (
            ((private_notes / directory, True),)
            if saved_only
            else ((working_plans_root(home).with_name(directory), False), (private_notes / directory, True))
        )
        for root, saved in roots:
            if _lexically_under(path, root):
                bound = _resolve(root.parent) / root.name if directory == WI_PROCESSING_LISTS_DIRECTORY else _resolve(root)
                if _resolve(path).is_relative_to(bound):
                    return directory, path.relative_to(root), saved
    raise ActionableError("計画の入力絶対パスが許可root外を指しています", next_action=PLAN_INPUT_NEXT_ACTION)


def _lexically_under(path: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        relative = path.absolute().relative_to(root.absolute())
    except ValueError:
        return False
    return not any(part in ("", ".", "..") for part in relative.parts)


def _relative_to(path: pathlib.Path, root: pathlib.Path) -> pathlib.PurePath | None:
    try:
        return _resolve(path).relative_to(_resolve(root))
    except OSError, ValueError:
        return None


def validate_list_path(value: str) -> pathlib.Path:
    relative = pathlib.PurePosixPath(value)
    match = _LIST_NAME_RE.fullmatch(relative.name)
    saved = re.fullmatch(r"([0-9]{4})/([0-9]{2})", relative.parent.as_posix())
    if (
        match is None
        or (saved is None and relative.parent != pathlib.PurePosixPath())
        or _bundle_kinds.kind_of_name(relative.name) not in _MAIN_CANDIDATE_KINDS
        or any(character in _FORBIDDEN_NAME_CHARACTERS or ord(character) < 0x20 for character in relative.name)
    ):
        raise ActionableError(f"処理対象WI一覧のパスが不正です: {value}", next_action=_LIST_PATH_NEXT_ACTION)
    # 作業先の名前には年月がないため、日が1〜31であることだけを確かめる。 pyfltr: allow-comment(判断の理由)
    year, month = (int(saved[1]), int(saved[2])) if saved is not None else (2000, 1)
    try:
        datetime.date(year, month, int(match["day"]))
    except ValueError as error:
        raise ActionableError(f"処理対象WI一覧の日付が不正です: {value}", next_action=_LIST_PATH_NEXT_ACTION) from error
    return pathlib.Path(relative)


def _creation_epoch(path: pathlib.Path) -> float | None:
    info = path.stat(follow_symlinks=False)
    value = getattr(info, "st_birthtime", None)
    if value is None:
        try:
            result = subprocess.run(
                ["stat", "--format=%W", "--", str(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except OSError:
            return None
        if result.returncode != 0:
            return None
        try:
            value = float(result.stdout.strip())
        except ValueError:
            return None
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def _birth_epoch(path: pathlib.Path) -> float:
    creation = _creation_epoch(path)
    if creation is not None:
        return creation
    modified_epoch = float(path.stat(follow_symlinks=False).st_mtime)
    match = _LIST_NAME_RE.fullmatch(path.name)
    if match is None or not 1 <= int(match.group("day")) <= 31:
        return modified_epoch
    day = int(match.group("day"))
    modified = datetime.datetime.fromtimestamp(modified_epoch)
    month = modified.replace(day=1)

    while True:
        try:
            candidate = month.replace(day=day)
        except ValueError:
            pass
        else:
            if candidate <= modified:
                return candidate.timestamp()
        month = (month - datetime.timedelta(days=1)).replace(day=1)


def file_birth_date(path: pathlib.Path) -> datetime.date:
    record = path.with_name(_bundle_kinds.CREATED_RECORD.name_for(path.stem))
    next_action = f"{record}のdateを計画の作成日（YYYY-MM-DD）へ直し、同じ操作を再実行する"
    if record.is_symlink():
        raise ActionableError(f"計画の作成日記録がシンボリックリンクです: {record}", next_action=next_action)
    try:
        content = record.read_text(encoding="utf-8")
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError) as error:
        raise ActionableError(f"計画の作成日記録を読み取れません: {record}: {error}", next_action=next_action) from error
    else:
        try:
            value = json.loads(content)
            date_text = value["date"]
            if not isinstance(date_text, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_text) is None:
                raise ValueError("dateはYYYY-MM-DD形式で指定してください")
            return datetime.date.fromisoformat(date_text)
        except (ValueError, KeyError, TypeError) as error:
            raise ActionableError(f"計画の作成日記録が不正です: {record}: {error}", next_action=next_action) from error
    return datetime.datetime.fromtimestamp(_birth_epoch(path)).date()


def _checkout_name(name: str) -> str:
    kind = _bundle_kinds.kind_of_name(name)
    if name.startswith(("ci-", "wi-")):
        return _bundle_kinds.sibling_name(name, _bundle_kinds.EXEC_REVIEW) if kind is _bundle_kinds.SIMILAR_REVIEW else name
    if kind in (_bundle_kinds.EXEC_REVIEW, _bundle_kinds.BUGS, _bundle_kinds.SIMILAR_REVIEW):
        return _bundle_kinds.main_name_of(name) or name
    return name


def reject_recreating_saved_table(target: pathlib.Path) -> None:
    name = _checkout_name(target.name)
    if target.with_name(name).exists():
        return
    notes = private_notes_root()
    for directory in PLAN_DIRECTORIES:
        if _relative_to(target, working_lists_root(None, directory)) is None:
            continue
        root = saved_plans_root(notes, directory)
        saved = sorted(
            path for path in (root / "ci" / name, *root.glob(f"[0-9]*/[0-9]*/{glob.escape(name)}")) if path.is_file()
        )
        if saved:
            raise ActionableError(
                f"この表は保存済みで、作業先にない: {target}",
                next_action=f"`atk wi-processing-lists checkout {saved[-1]}`で取り直してから、同じコマンドを再実行する",
            )


def reject_saved_plans_root_write(
    target: pathlib.Path | str,
    *,
    private_notes: pathlib.Path | str | None = None,
) -> None:
    notes = private_notes_root(private_notes)
    path = pathlib.Path(target)
    for directory in reversed(PLAN_DIRECTORIES):
        root = notes / directory
        relative = (
            path.absolute().relative_to(root.absolute())
            if directory == WI_PROCESSING_LISTS_DIRECTORY and _lexically_under(path, root)
            else _relative_to(path, root)
        )
        if relative is not None:
            break
    else:
        return
    checkout = pathlib.PurePosixPath(*relative.parts)
    checkout = checkout.with_name(_checkout_name(checkout.name))
    next_action = (
        f"`atk wi-processing-lists checkout <保存元の絶対パス>`で {root / checkout} を取得する。"
        "更新後は`atk wi-processing-lists commit <取得先の絶対パス>`で取得元へ保存する"
    )
    raise ActionableError(f"保存先（{root}）のファイルは直接更新できない", next_action=next_action)
