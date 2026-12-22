"""`atk serve`の計画ファイル画面が読む計画rootの定義と、root配下の対象判定、走査、全文検索。

ローカルの計画を読む`_atk/serve/plans/`と、SSH先で動くリモートヘルパー（`atk_serve_plans_remote_helper.py`）が
本モジュールを共有し、同じ判定で一覧・本文・検索・変更通知の対象を決める。
リモートヘルパーは`uv run --no-project --with watchdog --with platformdirs`で起動するため、本モジュールと
importするすべてのモジュールは標準ライブラリ、`platformdirs`、`watchdog`と、それらだけに依存する`agent_toolkit`の
モジュールに限る。Markdownの描画など重い依存を持つ処理は`_atk/serve/plans/`に置く。
"""

from __future__ import annotations

import dataclasses
import logging
import os
import pathlib
import stat
import typing
from collections.abc import Callable, Iterable, Iterator

from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common import storage_locations
from agent_toolkit._plan import bundle_kinds as _bundle_kinds
from agent_toolkit._plan import creation_times as _creation_times
from agent_toolkit._plan import locations as _locations

logger = logging.getLogger(__name__)

NEW_SOURCE_ID = "private-notes-plans"
"""保存済み計画root（`private-notes/plans/`）の保存元ID。"""
LEGACY_SOURCE_ID = "claude-plans"
"""作業中の計画root（`~/.claude/plans`）の保存元ID。"""
NEW_PORTABLE_ROOT = "$(atk config get private_notes)/plans"
LEGACY_PORTABLE_ROOT = "~/.claude/plans"
WI_LISTS_SAVED_SOURCE_ID = "private-notes-wi-processing-lists"
WI_LISTS_WORKING_SOURCE_ID = "claude-wi-processing-lists"


@dataclasses.dataclass(frozen=True, slots=True)
class RootSpec:
    source_id: str
    path: pathlib.Path
    portable_path: str
    # root解決前に判明した障害（例: private_notes解決失敗）を保持する。
    warning: str | None = None

    migrate_legacy_ctime: bool | None = None


def _canonical(path: pathlib.Path) -> pathlib.Path:
    return path.expanduser().resolve()


def migrates_legacy_ctime(source_id: str, migrate_legacy_ctime: bool | None) -> bool:
    if migrate_legacy_ctime is not None:
        return migrate_legacy_ctime
    return source_id in ("", LEGACY_SOURCE_ID)


def normalize_root_specs(specs: Iterable[RootSpec]) -> tuple[RootSpec, ...]:
    normalized: list[RootSpec] = []
    for spec in specs:
        path = _canonical(spec.path)
        migrate_legacy = migrates_legacy_ctime(spec.source_id, spec.migrate_legacy_ctime)
        candidate = dataclasses.replace(spec, path=path, migrate_legacy_ctime=migrate_legacy)
        duplicate_index: int | None = None
        for index, existing in enumerate(normalized):
            if path == existing.path:
                duplicate_index = index
                break
            try:
                if path.exists() and existing.path.exists() and path.samefile(existing.path):
                    duplicate_index = index
                    break
            except OSError:
                continue
        if duplicate_index is None:
            normalized.append(candidate)
        elif candidate.migrate_legacy_ctime and not normalized[duplicate_index].migrate_legacy_ctime:
            normalized[duplicate_index] = dataclasses.replace(normalized[duplicate_index], migrate_legacy_ctime=True)
    return tuple(normalized)


def explicit_root_spec(root: str | pathlib.Path) -> RootSpec:
    path = _canonical(pathlib.Path(root))
    legacy = _canonical(_locations.working_plans_root())
    portable = LEGACY_PORTABLE_ROOT if path == legacy else str(path).replace("\\", "/")
    return RootSpec(source_id="", path=path, portable_path=portable)


def _private_notes_result() -> tuple[pathlib.Path | None, str | None]:
    try:
        value = _private_notes.default_private_notes()
    except Exception as error:  # noqa: BLE001  # 取得失敗を警告として呼び出し元へ返す
        warning = f"private_notesの取得に失敗しました: {error}"
        logger.warning("%s。旧rootを継続します", warning)
        return None, warning
    return _canonical(pathlib.Path(value)), None


def default_root_specs() -> tuple[RootSpec, ...]:
    specs: list[RootSpec] = []
    private_notes, warning = _private_notes_result()
    if private_notes is not None:
        specs.append(
            RootSpec(
                source_id=NEW_SOURCE_ID,
                path=private_notes / _locations.NEW_PLANS_DIRECTORY,
                portable_path=NEW_PORTABLE_ROOT,
                migrate_legacy_ctime=False,
            )
        )
    else:
        specs.append(
            RootSpec(
                source_id=NEW_SOURCE_ID,
                path=_locations.unresolved_private_notes_plans_root(),
                portable_path=NEW_PORTABLE_ROOT,
                warning=warning or "private_notesを解決できません",
                migrate_legacy_ctime=False,
            )
        )
    specs.append(
        RootSpec(
            source_id=LEGACY_SOURCE_ID,
            path=_locations.working_plans_root(),
            portable_path=LEGACY_PORTABLE_ROOT,
            migrate_legacy_ctime=True,
        )
    )
    directory = _locations.WI_PROCESSING_LISTS_DIRECTORY
    roots = [(WI_LISTS_WORKING_SOURCE_ID, _locations.working_plans_root().with_name(directory), f"~/.claude/{directory}")]
    if private_notes is not None:
        roots.insert(0, (WI_LISTS_SAVED_SOURCE_ID, private_notes / directory, _locations.PORTABLE_PLAN_PREFIX + directory))
    specs.extend(
        RootSpec(source_id=source_id, path=path, portable_path=portable, migrate_legacy_ctime=False)
        for source_id, path, portable in roots
        if not path.is_symlink()
    )
    return normalize_root_specs(specs)


def is_target_path(
    path: pathlib.Path, root: pathlib.Path, source_id: str = "", *, resolved_root: pathlib.Path | None = None
) -> bool:
    """`path`が表示する種別・`root`配下・非dotdirの全条件を満たすか判定する。

    読取・検索・変更監視の3つの処理が同一の対象集合を返すよう、この判定を1箇所へ集約する。
    `~/.claude/plans`では現行形式の種別だけを真とし、`private-notes/plans/`と設定で明示したrootでは
    旧形式の付属ファイルも対象に含める。
    `root`自身がドット配下（`~/.claude/plans`など）でも対象に含めるよう、判定は`root`からの相対パスに対して行う。
    シンボリックリンクを解決してから相対化するため、`root`外を指すリンクは対象外となる。
    走査のように同じ`root`で繰り返し判定する呼び出し元は、解決済みの`root`を`resolved_root`へ渡して
    ファイルごとの`root`の解決を省く。
    """
    if not _bundle_kinds.is_viewable_name(path.name, current_only=source_id in (LEGACY_SOURCE_ID, WI_LISTS_WORKING_SOURCE_ID)):
        return False
    try:
        rel = path.resolve().relative_to(resolved_root if resolved_root is not None else root.resolve())
    except ValueError:
        return False
    return not any(part.startswith(".") for part in rel.parts)


def is_listed_path(
    path: pathlib.Path, root: pathlib.Path, source_id: str = "", *, resolved_root: pathlib.Path | None = None
) -> bool:
    if not is_target_path(path, root, source_id, resolved_root=resolved_root):
        return False
    return _is_listed_name(path)


def _is_listed_name(path: pathlib.Path) -> bool:
    main_exists = False
    if _bundle_kinds.is_review_table_name(path.name):
        main_name = _bundle_kinds.main_name_of(path.name)
        main_exists = main_name is not None and path.with_name(main_name).is_file()
    return _bundle_kinds.is_listed_name(path.name, main_exists=main_exists)


def host_info(root: pathlib.Path) -> dict[str, str]:
    home = str(storage_locations.process_home()).replace("\\", "/")
    return {
        "root": str(root).replace("\\", "/"),
        "home": home,
        "os_type": os.name,
        "os_name": os.name,
    }


def root_info(spec: RootSpec) -> dict[str, typing.Any]:
    info: dict[str, typing.Any] = {
        "source_id": spec.source_id,
        "portable_root": spec.portable_path,
    }
    if spec.warning is not None:
        info["warning"] = spec.warning
    return info


def root_warning(root: pathlib.Path) -> str | None:
    if root.exists() and not root.is_dir():
        return "rootがディレクトリではありません"
    return None


def root_status(warning: str | None) -> dict[str, str]:
    if warning is None:
        return {"status": "ok", "message": ""}
    return {"status": "warning", "message": warning}


def scan_root(
    root: pathlib.Path,
    host: str,
    source_id: str = "",
    *,
    migrate_legacy_ctime: bool | None = None,
    check_stop: Callable[[], None] | None = None,
    on_unreadable: Callable[[], None] | None = None,
) -> tuple[list[dict[str, typing.Any]], str | None]:
    """`root`を走査し、一覧の項目とroot単位の警告を返す。

    項目は`path`・`name`・`mtime_epoch`・`ctime_epoch`を持つ辞書とし、作成日時は作成日時インデックスで
    初回観測時刻を保つ。rootの非ディレクトリ・権限不足は呼び出し元が他rootの処理を継続できるよう、
    警告本文として返す。rootの不在は通常の状態として空の一覧だけを返す。rootは自動作成しない。
    `check_stop`はファイル1件ごとに呼び、送出した例外で走査を打ち切る。打ち切った走査はインデックスを更新しない。
    `on_unreadable`は、警告にせず一覧から除いた配下のディレクトリごとに呼ぶ。結果を使い回す呼び出し元が、欠けた一覧を見分ける。
    pyfltr: allow-comment
    """
    warning = root_warning(root)
    if warning is not None:
        return [], warning

    if not root.is_dir():
        return [], None

    scanned: list[dict[str, typing.Any]] = []
    observed: dict[str, float] = {}
    resolved_root = root.resolve()
    current_only = source_id in (LEGACY_SOURCE_ID, WI_LISTS_WORKING_SOURCE_ID)
    try:
        for path, is_symlink in _iter_files(root, on_unreadable):
            if check_stop is not None:
                check_stop()
            try:
                if is_symlink:
                    if not path.is_file() or not is_listed_path(path, root, source_id, resolved_root=resolved_root):
                        continue
                elif not _bundle_kinds.is_viewable_name(path.name, current_only=current_only) or not _is_listed_name(path):
                    continue
                st = path.stat()
            except OSError as error:
                warning = f"rootの走査に失敗しました: {error}"
                continue
            rel = path.relative_to(root).as_posix()
            observed[rel] = _creation_times.observed_creation_epoch(st)
            scanned.append({"path": rel, "name": path.name, "mtime_epoch": st.st_mtime})
    except OSError as error:
        warning = f"rootの走査に失敗しました: {error}"

    resolved = _creation_times.update_creation_time_index(
        host,
        root,
        observed,
        migrate_legacy=migrates_legacy_ctime(source_id, migrate_legacy_ctime),
    )
    return [{**item, "ctime_epoch": resolved[item["path"]]} for item in scanned], warning


def _iter_files(root: pathlib.Path, on_unreadable: Callable[[], None] | None = None) -> Iterator[tuple[pathlib.Path, bool]]:
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            iterator = os.scandir(directory)
        except OSError:
            # `root`自身を読めない失敗は呼び出し側の警告へ渡す。
            # 配下の読めないディレクトリは`Path.rglob`と同じく走査から除き、結果に含めない。
            if directory == root:
                raise
            if on_unreadable is not None:
                on_unreadable()
            continue
        with iterator as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(pathlib.Path(entry.path))
                elif entry.is_symlink():
                    yield pathlib.Path(entry.path), True
                elif entry.is_file(follow_symlinks=False):
                    yield pathlib.Path(entry.path), False


def _raise_unless_deleted(error: OSError) -> None:
    if not isinstance(error, FileNotFoundError):
        raise error


def _search_paths(root: pathlib.Path, *, strict_io: bool) -> Iterator[pathlib.Path]:
    if strict_io:
        for directory, _, names in root.walk(on_error=_raise_unless_deleted):
            yield from (directory / name for name in names)
    else:
        yield from root.rglob("*")


def search_root(
    root: pathlib.Path,
    query: str,
    source_id: str = "",
    *,
    check_stop: Callable[[], None] | None = None,
    strict_io: bool = False,
) -> set[str]:
    needle = query.casefold()
    if strict_io:
        try:
            if not stat.S_ISDIR(root.stat().st_mode):
                return set()
        except FileNotFoundError:
            return set()
    elif not root.is_dir():
        return set()
    matched: set[str] = set()
    resolved_root = root.resolve()
    try:
        for path in _search_paths(root, strict_io=strict_io):
            if check_stop is not None:
                check_stop()
            try:
                regular = stat.S_ISREG(path.stat().st_mode) if strict_io else path.is_file()
            except FileNotFoundError:
                continue
            if not regular or not is_target_path(path, root, source_id, resolved_root=resolved_root):
                continue
            if not needle:
                matched.add(path.relative_to(root).as_posix())
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue
            except OSError:
                if strict_io:
                    raise
                continue
            if needle in text.casefold():
                matched.add(path.relative_to(root).as_posix())
    except OSError:
        if strict_io:
            raise
        # 空の検索語は全件の一致を返すため、走査の失敗では途中までの結果を返さない。
        return matched if needle else set()
    return matched


def resolve_under_root(root: pathlib.Path, rel: str, source_id: str = "", *, strict_io: bool = False) -> pathlib.Path | None:

    target = (root / rel).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    try:
        regular = stat.S_ISREG(target.stat().st_mode) if strict_io else target.is_file()
    except FileNotFoundError:
        return None
    if not regular or not is_target_path(target, root, source_id):
        return None
    return target
