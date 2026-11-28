"""計画ファイルの保存先（`~/.claude/plans`と`private-notes/plans/`）の解決、参照表記とパスの検証を扱う共通モジュール。

新規計画は`~/.claude/plans/`直下で作業し、実行レビュー完了後は作成日の年月階層を付けて
private-notesへ移す。計画本文が同じ計画に属する付属ファイルを参照する場合は、固定接頭辞
`~/.claude/plans/`とファイル名を用い、接頭辞を展開せずその参照を含む計画ファイルの
ディレクトリを基準に解決する。これにより計画が`~/.claude/plans`と`private-notes/plans/`のどちらにあっても
同じ参照値が同じ実体を指す。計画の外にあるキューmetadataの`plan_file`は基準となる
計画ファイルを持たないため、移動後の位置を表す`$(atk config get private_notes)/`を
固定接頭辞として用いる。既存の日付階層の作業ファイル、計画本文に残る可搬表記および
過去に保存された絶対パスは読み取り互換として受理する。
本モジュールはシェルを起動せず、参照値を通常の相対パスとして検証する。
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import subprocess
from typing import Literal

from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common import wi_layout as _wi_layout
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._plan import bundle_kinds as _bundle_kinds

PORTABLE_PLAN_PREFIX = "$(atk config get private_notes)/"
"""キューmetadataの`plan_file`と、計画本文に残る既存参照で受理する固定可搬接頭辞。"""

PLAN_ADJUNCT_REFERENCE_PREFIX = "~/.claude/plans/"
"""計画本文が同じ計画に属する付属ファイルを参照する固定接頭辞。"""

NEW_PLANS_DIRECTORY: Literal["plans"] = "plans"
"""既存のprivate-notes直下の計画root名。"""

WI_PROCESSING_LISTS_DIRECTORY: Literal["wi-processing-lists"] = "wi-processing-lists"
type PlanDirectory = Literal["plans", "wi-processing-lists"]
PLAN_DIRECTORIES = (NEW_PLANS_DIRECTORY, WI_PROCESSING_LISTS_DIRECTORY)

_UNRESOLVED_PRIVATE_NOTES_DIRNAME = ".plans-viewer-private-notes-unresolved"


_MAIN_CANDIDATE_KINDS = (_bundle_kinds.MAIN, _bundle_kinds.HANDOFF)
_FORBIDDEN_NAME_CHARACTERS = set('/\\:*?"<>|')
PLAN_NAME_FORMAT = "dd-HHmm_<名称>.md（衝突時は名称の後に-<小文字16進数4桁>）"
"""現行の計画作成処理が生成する名前の説明。"""
_CURRENT_MAIN_RE = re.compile(r"(?P<day>[0-9]{2})-(?P<time>[0-9]{4})_(?P<label>.+)\.md\Z")
_CANONICAL_MAIN_RE = re.compile(r"(?P<day>[0-9]{2})-(?P<label>.+)-(?P<token>[0-9a-f]{4})\.md\Z")
_MIGRATED_MAIN_RE = re.compile(r"(?P<day>[0-9]{2})-(?P<legacy_name>.+\.md)\Z")
_SAVED_PLAN_PATH_NEXT_ACTION = f"`private-notes/plans/`相対のyyyy/MM/{PLAN_NAME_FORMAT}の形式で指定し直す"
_WORKING_PLAN_PATH_NEXT_ACTION = f"`~/.claude/plans`直下の{PLAN_NAME_FORMAT}の形式で指定し直す"
PLAN_INPUT_NEXT_ACTION = (
    f"`~/.claude/plans`直下の{PLAN_NAME_FORMAT}、`private-notes/plans/`相対のyyyy/MM/<ファイル名>、"
    "またはこれらのroot配下の絶対パスで指定し直す。作業中の計画は`atk plans list`で確認できる"
)
_MIGRATED_PLAN_PATH_NEXT_ACTION = "`private-notes/plans/`相対のyyyy/MM/dd-{旧ファイル名}の形式で指定し直す"
_PLAN_FILE_VALUE_NEXT_ACTION = (
    "plan_fileを`$(atk config get private_notes)/plans/yyyy/MM/<ファイル名>`の可搬表記か、"
    "`private-notes/plans/`または`~/.claude/plans`配下の絶対パスで指定し直す"
)
_ADJUNCT_REFERENCE_NEXT_ACTION = (
    f"計画本文の参照値を`{PLAN_ADJUNCT_REFERENCE_PREFIX}<同じディレクトリのファイル名>`の形式へ直す"
)


def private_notes_root(
    private_notes: pathlib.Path | str | None = None,
    *,
    home: pathlib.Path | str | None = None,
) -> pathlib.Path:
    """private-notesのrootを解決する。

    明示値、`AGENT_TOOLKIT_PRIVATE_NOTES`、既存の`~/private-notes`、
    `platformdirs`の順で採用する。root自体を自動作成しない。
    """
    if private_notes is not None:
        return pathlib.Path(private_notes).expanduser()
    return _private_notes.default_private_notes(pathlib.Path(home).expanduser() if home is not None else None)


def find_wi_source(name: str, root: pathlib.Path) -> pathlib.Path | None:
    fixed = next((path for path in _wi_layout.iter_entry_paths(root) if path.name == name), None)
    if fixed is not None:
        return fixed
    return next(
        (directory / name for directory in sorted(root.iterdir()) if directory.is_dir() and (directory / name).is_file()), None
    )


def new_plans_root(private_notes: pathlib.Path | str | None = None) -> pathlib.Path:
    return private_notes_root(private_notes) / NEW_PLANS_DIRECTORY


def working_plans_root(home: pathlib.Path | str | None = None) -> pathlib.Path:
    """実行レビュー完了まで使う、Claude Codeの設定ディレクトリ配下の`plans`の絶対パスを返す。

    `CLAUDE_CONFIG_DIR`が未設定なら`~/.claude/plans`となる。
    """
    home_path = pathlib.Path(home).expanduser() if home is not None else None
    return _host_homes.claude_config_dir(home=home_path) / "plans"


def legacy_plans_root(home: pathlib.Path | str | None = None) -> pathlib.Path:
    """旧直下形式も残る`~/.claude/plans`の絶対パスを返す。"""
    return working_plans_root(home)


def unresolved_private_notes_plans_root(home: pathlib.Path | str | None = None) -> pathlib.Path:
    """private-notesを解決できない場合に保存済み計画rootとして示す、実在しないディレクトリの絶対パスを返す。

    Claude Codeの設定ディレクトリ配下に置き、`atk serve`の計画ファイル画面とSSH先のヘルパーが同じ値を使う。
    """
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
        raise ActionableError("保存先が許可された保存root外を指しています", next_action=PLAN_INPUT_NEXT_ACTION)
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


def _validate_portable_remainder(remainder: str) -> pathlib.PurePosixPath:
    if not remainder or "$(" in remainder or "\x00" in remainder:
        raise ActionableError(
            "計画ファイルの可搬パスが空、または別のシェル式を含んでいます", next_action=_PLAN_FILE_VALUE_NEXT_ACTION
        )
    if "\\" in remainder:
        raise ActionableError(
            "計画ファイルの可搬パスにWindows区切り文字を指定できません", next_action=_PLAN_FILE_VALUE_NEXT_ACTION
        )
    relative = pathlib.PurePosixPath(remainder)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
        raise ActionableError(
            "計画ファイルの可搬パスはprivate-notes配下の相対パスで指定してください", next_action=_PLAN_FILE_VALUE_NEXT_ACTION
        )
    return relative


def validate_plan_relative_path(relative_path: pathlib.Path | str) -> pathlib.Path:
    raw = os.fspath(relative_path)
    if not raw or "$(" in raw or "\x00" in raw or "\\" in raw:
        raise ActionableError("計画ファイルの相対パスが不正です", next_action=_SAVED_PLAN_PATH_NEXT_ACTION)
    relative = pathlib.PurePosixPath(raw)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
        raise ActionableError(
            "計画ファイルの相対パスはplans root配下で指定してください", next_action=_SAVED_PLAN_PATH_NEXT_ACTION
        )
    if len(relative.parts) != 3:
        raise ActionableError(
            "計画ファイルはyyyy/MM/ファイル名の形式で指定してください", next_action=_SAVED_PLAN_PATH_NEXT_ACTION
        )
    year_text, month_text, filename = relative.parts
    if not (re.fullmatch(r"[0-9]{4}", year_text) and re.fullmatch(r"[0-9]{2}", month_text)):
        raise ActionableError("計画ファイルの年月ディレクトリが不正です", next_action=_SAVED_PLAN_PATH_NEXT_ACTION)
    match = _CURRENT_MAIN_RE.fullmatch(filename) or _CANONICAL_MAIN_RE.fullmatch(filename)
    if match is None or _bundle_kinds.kind_of_name(filename) not in _MAIN_CANDIDATE_KINDS:
        raise ActionableError(
            f"計画ファイル名は{PLAN_NAME_FORMAT}の形式で指定してください",
            next_action=_SAVED_PLAN_PATH_NEXT_ACTION,
        )
    label = match.group("label")
    if not label or any(character in _FORBIDDEN_NAME_CHARACTERS or ord(character) < 0x20 for character in label):
        raise ActionableError("計画ファイル名に使用できない文字が含まれています", next_action=_SAVED_PLAN_PATH_NEXT_ACTION)
    try:
        datetime.date(int(year_text), int(month_text), int(match.group("day")))
    except ValueError as error:
        raise ActionableError("計画ファイル名の日付が不正です", next_action=_SAVED_PLAN_PATH_NEXT_ACTION) from error
    return pathlib.Path(*relative.parts)


def validate_working_plan_relative_path(relative_path: pathlib.Path | str) -> pathlib.Path:
    """`~/.claude/plans`直下のメイン計画パスを検証して返す。"""
    raw = os.fspath(relative_path)
    if not raw or "$(" in raw or "\x00" in raw or "\\" in raw:
        raise ActionableError("作業中の計画ファイルの相対パスが不正です", next_action=_WORKING_PLAN_PATH_NEXT_ACTION)
    relative = pathlib.PurePosixPath(raw)
    if relative.is_absolute() or len(relative.parts) != 1 or relative.parts[0] in ("", ".", ".."):
        raise ActionableError(
            "作業中の計画ファイルは`~/.claude/plans`直下のファイル名で指定してください",
            next_action=_WORKING_PLAN_PATH_NEXT_ACTION,
        )
    filename = relative.name
    canonical = _CURRENT_MAIN_RE.fullmatch(filename) or _CANONICAL_MAIN_RE.fullmatch(filename)
    migrated = _MIGRATED_MAIN_RE.fullmatch(filename)
    if _bundle_kinds.kind_of_name(filename) not in _MAIN_CANDIDATE_KINDS:
        raise ActionableError("付属ファイルはメイン計画として指定できません", next_action=_WORKING_PLAN_PATH_NEXT_ACTION)
    if canonical is not None:
        label = canonical.group("label")
        if not label or any(character in _FORBIDDEN_NAME_CHARACTERS or ord(character) < 0x20 for character in label):
            raise ActionableError(
                "作業中の計画ファイル名に使用できない文字が含まれています", next_action=_WORKING_PLAN_PATH_NEXT_ACTION
            )
        day = int(canonical.group("day"))
    elif migrated is not None:
        legacy_name = migrated.group("legacy_name")
        if _bundle_kinds.kind_of_name(legacy_name) not in _MAIN_CANDIDATE_KINDS or any(
            character in _FORBIDDEN_NAME_CHARACTERS or ord(character) < 0x20 for character in legacy_name
        ):
            raise ActionableError(
                "作業中の移行済み計画ファイル名に使用できない文字が含まれています", next_action=_WORKING_PLAN_PATH_NEXT_ACTION
            )
        day = int(migrated.group("day"))
    else:
        raise ActionableError(
            f"作業中の計画ファイル名は{PLAN_NAME_FORMAT}の形式で指定してください",
            next_action=_WORKING_PLAN_PATH_NEXT_ACTION,
        )
    if not 1 <= day <= 31:
        raise ActionableError("作業中の計画ファイル名の日が不正です", next_action=_WORKING_PLAN_PATH_NEXT_ACTION)
    return pathlib.Path(filename)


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
    """保存先の年月を決める日時を返す。

    作成日時を取得できない環境では、日付付きの名前は更新日時以前で
    名前の日を満たす最も近い有効日付を使い、一般名は更新日時を使う。
    """
    creation = _creation_epoch(path)
    if creation is not None:
        return creation
    modified_epoch = float(path.stat(follow_symlinks=False).st_mtime)
    match = _MIGRATED_MAIN_RE.fullmatch(path.name)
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


def validate_migrated_plan_relative_path(relative_path: pathlib.Path | str) -> pathlib.Path:
    raw = os.fspath(relative_path)
    if not raw or "$(" in raw or "\x00" in raw or "\\" in raw:
        raise ActionableError("移行済み計画ファイルの相対パスが不正です", next_action=_MIGRATED_PLAN_PATH_NEXT_ACTION)
    relative = pathlib.PurePosixPath(raw)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
        raise ActionableError(
            "移行済み計画ファイルはplans root配下で指定してください", next_action=_MIGRATED_PLAN_PATH_NEXT_ACTION
        )
    if len(relative.parts) != 3:
        raise ActionableError(
            "移行済み計画ファイルはyyyy/MM/dd-{旧ファイル名}の形式で指定してください",
            next_action=_MIGRATED_PLAN_PATH_NEXT_ACTION,
        )
    year_text, month_text, filename = relative.parts
    match = _MIGRATED_MAIN_RE.fullmatch(filename)
    if not (re.fullmatch(r"[0-9]{4}", year_text) and re.fullmatch(r"[0-9]{2}", month_text) and match):
        raise ActionableError(
            "移行済み計画ファイルの年月またはファイル名が不正です", next_action=_MIGRATED_PLAN_PATH_NEXT_ACTION
        )
    legacy_name = match.group("legacy_name")
    if _bundle_kinds.kind_of_name(legacy_name) not in _MAIN_CANDIDATE_KINDS or any(
        character in _FORBIDDEN_NAME_CHARACTERS or ord(character) < 0x20 for character in legacy_name
    ):
        raise ActionableError(
            "移行済み計画ファイル名に使用できない文字が含まれています", next_action=_MIGRATED_PLAN_PATH_NEXT_ACTION
        )
    try:
        datetime.date(int(year_text), int(month_text), int(match.group("day")))
    except ValueError as error:
        raise ActionableError("移行済み計画ファイルの日付が不正です", next_action=_MIGRATED_PLAN_PATH_NEXT_ACTION) from error
    return pathlib.Path(*relative.parts)


def main_candidate_path(path: pathlib.Path) -> pathlib.Path | None:
    kind = _bundle_kinds.kind_of_name(path.name)
    if kind in (_bundle_kinds.DETAIL, _bundle_kinds.BUGS):
        main_name = _bundle_kinds.main_name_of(path.name)
        return None if main_name is None else path.with_name(main_name)
    if kind in _MAIN_CANDIDATE_KINDS:
        return path
    return None


def resolve_plan_file(
    value: pathlib.Path | str,
    *,
    private_notes: pathlib.Path | str | None = None,
    home: pathlib.Path | str | None = None,
    allow_legacy_absolute: bool = True,
    allow_working_fallback: bool = True,
) -> pathlib.Path:
    """保存済み計画参照を実ファイルパスへ解決する。

    portable値はprivate-notes内へ限定する。保存先が存在せず、同じファイル名の
    直下作業ファイルまたは同じ日付相対パスの作業ファイルが存在する場合は作業実体を返す。過去の絶対パスは
    既存データを読むために互換形式として受理する。
    """
    raw = os.fspath(value)
    if not raw:
        raise ActionableError("plan_fileが空です", next_action=_PLAN_FILE_VALUE_NEXT_ACTION)
    notes_path = private_notes_root(private_notes)
    notes = _resolve(notes_path)
    working_plans = working_plans_root(home)
    if raw.startswith(PORTABLE_PLAN_PREFIX):
        relative = _validate_portable_remainder(raw[len(PORTABLE_PLAN_PREFIX) :])
        candidate = _resolve(notes / relative)
        directory = relative.parts[0] if relative.parts else None
        if not candidate.is_relative_to(notes) or (
            directory in PLAN_DIRECTORIES and not candidate.is_relative_to(notes / directory)
        ):
            raise ActionableError(
                "計画ファイルの可搬パスが指定の保存root外を指しています", next_action=_PLAN_FILE_VALUE_NEXT_ACTION
            )
        if candidate.exists():
            return candidate
        if allow_working_fallback and directory is not None and directory in PLAN_DIRECTORIES:
            working_root = _resolve(working_plans.parent) / directory
            if directory == NEW_PLANS_DIRECTORY:
                working_root = _resolve(working_root)
            if len(relative.parts) == 4:
                direct_candidate = _resolve(working_root / relative.name)
                direct_main = main_candidate_path(direct_candidate)
                try:
                    if direct_main is None:
                        raise ValueError("計画ファイルの種別が不正です")
                    validate_working_plan_relative_path(direct_main.name)
                except ValueError:
                    pass
                else:
                    if direct_candidate.exists():
                        if not direct_candidate.is_relative_to(working_root):
                            raise ActionableError(
                                "計画ファイルの作業パスが指定の作業root外を指しています",
                                next_action=_PLAN_FILE_VALUE_NEXT_ACTION,
                            )
                        return direct_candidate
            working_candidate = _resolve(working_root.joinpath(*relative.parts[1:]))
            if working_candidate.exists():
                if not working_candidate.is_relative_to(working_root):
                    raise ActionableError(
                        "計画ファイルの作業パスが指定の作業root外を指しています", next_action=_PLAN_FILE_VALUE_NEXT_ACTION
                    )
                return working_candidate
        return candidate
    if "$(" in raw:
        raise ActionableError(
            "plan_fileには固定された可搬接頭辞以外のシェル式を指定できません", next_action=_PLAN_FILE_VALUE_NEXT_ACTION
        )
    path = pathlib.Path(raw).expanduser()
    if not path.is_absolute():
        raise ActionableError("plan_fileは可搬表記または絶対パスで指定してください", next_action=_PLAN_FILE_VALUE_NEXT_ACTION)
    resolved = _resolve(path)
    working_roots = tuple(working_plans.with_name(directory) for directory in PLAN_DIRECTORIES)
    saved_roots = tuple(notes_path / directory for directory in PLAN_DIRECTORIES)
    for root in (*saved_roots, *working_roots):
        if not _lexically_under(path, root):
            continue
        bound = _resolve(root.parent) / root.name if root.name == WI_PROCESSING_LISTS_DIRECTORY else _resolve(root)
        if not resolved.is_relative_to(bound):
            raise ActionableError(
                "計画ファイルのシンボリックリンクが許可root外を指しています", next_action=_PLAN_FILE_VALUE_NEXT_ACTION
            )
    if resolved.is_relative_to(notes) or any(resolved.is_relative_to(_resolve(root)) for root in working_roots):
        return resolved
    if allow_legacy_absolute:
        return resolved
    raise ActionableError(
        "plan_fileが許可された`private-notes/plans/`の外を指しています", next_action=_PLAN_FILE_VALUE_NEXT_ACTION
    )


def reject_saved_plans_root_write(
    target: pathlib.Path | str,
    *,
    private_notes: pathlib.Path | str | None = None,
) -> None:
    """保存済み計画rootの配下を指すパスへの直接書込みを`ActionableError`で拒否する。

    書込補助処理が保存済みのファイルを直接書き換えると、private-notesに所有者のいない未コミット差分が残る。
    """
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

    kind = _bundle_kinds.kind_of_name(checkout.name)
    main_name = _bundle_kinds.main_name_of(checkout.name)
    if (
        kind in (_bundle_kinds.EXEC_REVIEW, _bundle_kinds.BUGS)
        and main_name is not None
        and not checkout.name.startswith("ci-")
    ):
        checkout = checkout.with_name(main_name)
    if directory == WI_PROCESSING_LISTS_DIRECTORY:
        next_action = f"{root / checkout}を作業側へ取得し、更新後に取得元へ保存する"
    else:
        next_action = (
            f"`atk plans checkout {checkout}`で`~/.claude/plans`へ取得して更新し、`atk plans commit {checkout}`で保存する"
        )
    raise ActionableError(f"保存済み計画の領域（{root}）のファイルは直接更新できない", next_action=next_action)


def is_plan_adjunct_reference(value: pathlib.Path | str) -> bool:
    return os.fspath(value).startswith(PLAN_ADJUNCT_REFERENCE_PREFIX)


def validate_adjunct_reference_name(name: str) -> str:
    if not name or "$(" in name or "\x00" in name:
        raise ActionableError("計画本文の参照値が空、またはシェル式を含んでいます", next_action=_ADJUNCT_REFERENCE_NEXT_ACTION)
    if "\\" in name:
        raise ActionableError("計画本文の参照値にWindows区切り文字を指定できません", next_action=_ADJUNCT_REFERENCE_NEXT_ACTION)
    if "/" in name or name in (".", ".."):
        raise ActionableError(
            "計画本文の参照値は計画ファイルと同じディレクトリのファイル名1件で指定してください",
            next_action=_ADJUNCT_REFERENCE_NEXT_ACTION,
        )
    return name


def resolve_plan_adjunct_reference(value: pathlib.Path | str, *, plan_path: pathlib.Path | str) -> pathlib.Path:
    """計画本文の付属ファイル参照を実ファイルパスへ解決する。

    接頭辞は展開せず、その参照を含む計画ファイルのディレクトリへファイル名を結合する。
    計画が`~/.claude/plans`と`private-notes/plans/`のどちらにあっても同じ参照値が同じ計画の実体を指す。
    """
    raw = os.fspath(value)
    if not is_plan_adjunct_reference(raw):
        raise ActionableError(
            f"計画本文の参照値は`{PLAN_ADJUNCT_REFERENCE_PREFIX}`から始めてください", next_action=_ADJUNCT_REFERENCE_NEXT_ACTION
        )
    name = validate_adjunct_reference_name(raw[len(PLAN_ADJUNCT_REFERENCE_PREFIX) :])
    return _resolve(pathlib.Path(plan_path)).parent / name


def to_portable_plan_file(
    path: pathlib.Path | str,
    *,
    private_notes: pathlib.Path | str | None = None,
    home: pathlib.Path | str | None = None,
) -> str:
    """保存rootまたは作業root内の絶対パスを、保存rootを識別できる可搬値に変換する。

    旧直下形式または過去のroot外絶対パスは読み取り互換のため絶対表記を維持する。
    """
    notes = _resolve(private_notes_root(private_notes))
    resolved = resolve_plan_file(path, private_notes=notes, home=home)
    relative = _relative_to(resolved, notes)
    if relative is not None and relative.parts and relative.parts[0] in PLAN_DIRECTORIES:
        return PORTABLE_PLAN_PREFIX + pathlib.PurePosixPath(*relative.parts).as_posix()
    working_plans = working_plans_root(home)
    for directory in PLAN_DIRECTORIES:
        working_root = working_plans.with_name(directory)
        working_relative = _relative_to(resolved, working_root)
        if working_relative is None:
            continue
        main_candidate = main_candidate_path(resolved)
        if main_candidate is None:
            return str(resolved)
        try:
            relative_main = _relative_to(main_candidate, working_root)
            if relative_main is None:
                raise ValueError("計画メインファイルが作業root外です")
            if len(relative_main.parts) == 1:
                validate_working_plan_relative_path(relative_main.as_posix())
            else:
                validate_plan_relative_path(relative_main.as_posix())
        except ValueError:
            return str(resolved)
        if len(relative_main.parts) == 1:
            birth_date = file_birth_date(main_candidate)
            portable_parts = (
                directory,
                f"{birth_date.year:04d}",
                f"{birth_date.month:02d}",
                *working_relative.parts,
            )
        else:
            portable_parts = (directory, *working_relative.parts)
        return PORTABLE_PLAN_PREFIX + pathlib.PurePosixPath(*portable_parts).as_posix()
    return str(resolved)


def stored_plan_file_path(
    value: pathlib.Path | str,
    *,
    private_notes: pathlib.Path | str | None = None,
) -> pathlib.Path:
    return resolve_plan_file(value, private_notes=private_notes)


plan_root = new_plans_root
work_plan_root = working_plans_root
portable_path = to_portable_plan_file
resolve_stored_plan_file = resolve_plan_file
is_valid_plan_relative_path = validate_plan_relative_path
