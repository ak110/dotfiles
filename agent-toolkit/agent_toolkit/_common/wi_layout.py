import datetime
import fnmatch
import os
import pathlib
import re
from collections.abc import Callable, Iterator

from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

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
            Check.MISTAKE.explain(f"WIのファイル名を年月へ解決できない: {filename}"),
            next_action="YYYYMMDD-HHMMSS-NNN.md形式のファイル名を指定する",
        )
    try:
        datetime.date.fromisoformat(filename[:8])
    except ValueError as error:
        raise ActionableError(
            Check.MISTAKE.explain(f"WIのファイル名の日付が不正: {filename}"), next_action="ファイル名の日付を修正して再実行する"
        ) from error
    return private_notes / filename[:4] / filename[4:6] / filename


def _glob_paths(
    root: pathlib.Path, pattern: str, on_error: Callable[[OSError], None] | None, *, missing_ok: bool = False
) -> Iterator[pathlib.Path]:
    if on_error is None:
        yield from root.glob(pattern)
        return
    first, _, rest = pattern.partition("/")
    try:
        children = list(root.iterdir())
    except NotADirectoryError:
        return
    except FileNotFoundError as error:
        if not missing_ok:
            on_error(error)
        return
    except OSError as error:
        on_error(error)
        return
    for child in children:
        if fnmatch.fnmatch(child.name, first):
            if rest:
                yield from _glob_paths(child, rest, on_error)
            else:
                yield child


def iter_entry_paths(
    private_notes: pathlib.Path,
    *,
    legacy_states: tuple[str, ...] = (),
    on_error: Callable[[OSError], None] | None = None,
) -> Iterator[pathlib.Path]:
    # Path.globは読めないディレクトリも空として扱う。報告の不在を決める呼出側には失敗を通知する。  # pyfltr: allow-comment
    names: set[str] = set()

    for path in sorted(
        _glob_paths(private_notes, "[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md", on_error),
        key=lambda path: os.path.normcase(os.fspath(path)),
    ):
        month_dir, name = os.path.split(os.fspath(path))
        year_dir, month = os.path.split(month_dir)
        if name in names or (
            DATED_NAME.fullmatch(name) is not None and (month != name[4:6] or os.path.basename(year_dir) != name[:4])
        ):
            raise ActionableError(
                Check.DATA.explain(f"WIの固定配置が重複しているか、ファイル名の年月と一致しない: {path}"),
                next_action="同名の項目を比較し、各ファイルを一意な名前とその年月の保存先へ修正する",
            )
        names.add(name)
        yield path
    for state in legacy_states:
        yield from sorted(_glob_paths(private_notes / state, "*.md", on_error, missing_ok=True))
