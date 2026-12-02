import datetime
import os
import pathlib
import re
from collections.abc import Iterator

from agent_toolkit._common.next_action import ActionableError

WI_TYPE_AWI = "awi"
WI_TYPE_UWI = "uwi"
WI_TYPES = (WI_TYPE_AWI, WI_TYPE_UWI)
_LEGACY_WI_TYPES = {"feedback": WI_TYPE_AWI, "tbd": WI_TYPE_UWI}


def normalized_wi_type(value: object) -> str | None:
    """旧形式の値も読み取る。保存時は現行の値だけを使う。  pyfltr: allow-comment"""
    if not isinstance(value, str) or not value:
        return None
    if value in WI_TYPES:
        return value
    return _LEGACY_WI_TYPES.get(value)


DATED_NAME = re.compile(r"\d{8}-\d{6}-\d{3,}\.md")
"""年月の固定保存先を名前から決められるWIファイル名。"""


def entry_path(private_notes: pathlib.Path, filename: str, *, fallback_date: datetime.date | None = None) -> pathlib.Path:
    if DATED_NAME.fullmatch(filename) is None:
        if pathlib.Path(filename).name == filename and "/" not in filename and "\\" not in filename:
            existing = [path for path in iter_entry_paths(private_notes) if path.name == filename]
            if len(existing) == 1:
                return existing[0]
            if not existing and fallback_date is not None and filename.endswith(".md") and filename not in {".", ".."}:
                return private_notes / f"{fallback_date.year:04d}" / f"{fallback_date.month:02d}" / filename
        raise ActionableError(
            f"WIのファイル名を年月へ解決できない: {filename}",
            next_action="YYYYMMDD-HHMMSS-NNN.md形式のファイル名を指定する",
        )
    try:
        datetime.date.fromisoformat(filename[:8])
    except ValueError as error:
        raise ActionableError(
            f"WIのファイル名の日付が不正: {filename}", next_action="ファイル名の日付を修正して再実行する"
        ) from error
    return private_notes / filename[:4] / filename[4:6] / filename


def iter_entry_paths(private_notes: pathlib.Path, *, legacy_states: tuple[str, ...] = ()) -> Iterator[pathlib.Path]:
    names: set[str] = set()

    for path in sorted(
        private_notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"), key=lambda path: os.path.normcase(os.fspath(path))
    ):
        month_dir, name = os.path.split(os.fspath(path))
        year_dir, month = os.path.split(month_dir)
        if name in names or (
            DATED_NAME.fullmatch(name) is not None and (month != name[4:6] or os.path.basename(year_dir) != name[:4])
        ):
            raise ActionableError(
                f"WIの固定配置が重複しているか、ファイル名の年月と一致しない: {path}",
                next_action="同名の項目を比較し、各ファイルを一意な名前とその年月の保存先へ修正する",
            )
        names.add(name)
        yield path
    for state in legacy_states:
        yield from sorted((private_notes / state).glob("*.md"))
