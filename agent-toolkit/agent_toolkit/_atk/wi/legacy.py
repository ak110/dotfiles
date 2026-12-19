# 旧レイアウトの読取互換では、現行状態名を独立した定数として固定する。

import datetime
import pathlib
import shutil
import sys
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi.constants import WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter, serialize_frontmatter, write_entry_text
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command

WI_STATE_INBOX = "inbox"
WI_STATE_PLANNING = "planning"
WI_STATE_PROCESSING = "processing"
WI_STATE_ADOPTED = "adopted"
WI_STATE_REJECTED = "rejected"
WI_STATES = (WI_STATE_INBOX, WI_STATE_PROCESSING, "hold", WI_STATE_PLANNING, WI_STATE_ADOPTED, WI_STATE_REJECTED)
"""旧ディレクトリ構成を読み取るための状態名。現行の保存状態が廃止した`planning`も走査対象に残す。"""
_LEGACY_TYPE_DIRECTORIES = {"feedback": WI_TYPE_AWI, "tbd": WI_TYPE_UWI}
"""旧2階層レイアウトの種別ディレクトリ名と、平坦レイアウトへ書き込む現行の`type`値の対応。"""


def legacy_entry_layout(path: pathlib.Path) -> tuple[str, str | None] | None:
    if path.suffix != ".md":
        return None
    parts = path.parts
    if len(parts) == 2 and parts[0] in WI_STATES:
        return parts[0], None
    if len(parts) == 3 and parts[1] in WI_STATES and (entry_type := _LEGACY_TYPE_DIRECTORIES.get(parts[0])) is not None:
        return parts[1], entry_type
    return None


def migrate_legacy_entry_text(text: str, layout: tuple[str, str | None]) -> str | None:
    state, entry_type = layout
    parsed = parse_frontmatter(text)
    if parsed is None:
        return None
    metadata, body = parsed
    if entry_type is not None and metadata.get("type") is None:
        ordered = {"target_repo": metadata["target_repo"]} if "target_repo" in metadata else {}
        ordered["type"] = entry_type
        ordered.update((key, value) for key, value in metadata.items() if key not in ordered)
        metadata = ordered
    metadata["state"] = WI_STATE_PROCESSING if state == WI_STATE_PLANNING else state
    return serialize_frontmatter(metadata, body)


def _plan_legacy_migration(
    private_notes: pathlib.Path, legacy_dirs: list[pathlib.Path]
) -> list[tuple[pathlib.Path, pathlib.Path, str]]:
    planned: list[tuple[pathlib.Path, pathlib.Path, str]] = []
    destinations: set[pathlib.Path] = set()
    destination_names: set[str] = set()
    errors: list[str] = []
    for legacy_dir in legacy_dirs:
        entry_type = _LEGACY_TYPE_DIRECTORIES.get(legacy_dir.name)
        for path in sorted(legacy_dir.rglob("*")):
            relative = path.relative_to(legacy_dir)
            if path.is_dir():
                if entry_type is None or len(relative.parts) != 1 or relative.parts[0] not in WI_STATES:
                    errors.append(f"未知のディレクトリ: {path}")
                continue
            if path.name == ".gitkeep":
                continue
            layout = legacy_entry_layout(path.relative_to(private_notes))
            if layout is None:
                errors.append(f"エントリとして解釈できないファイル: {path}")
                continue
            try:
                destination = entry_path(
                    private_notes, path.name, fallback_date=datetime.datetime.fromtimestamp(path.stat().st_mtime).date()
                )
            except ActionableError as error:
                errors.append(str(error))
                continue
            if destination.exists() or destination in destinations or destination.name in destination_names:
                errors.append(f"移行先が既に存在: {destination}")
                continue
            migrated = migrate_legacy_entry_text(path.read_text(encoding="utf-8"), layout)
            if migrated is None:
                errors.append(f"frontmatterが不正: {path}")
                continue
            destinations.add(destination)
            destination_names.add(destination.name)
            planned.append((path, destination, migrated))
    if errors:
        _outcome.report_failure(
            f"旧レイアウトの移行を中止した（{private_notes}）:\n" + "\n".join(f"- {error}" for error in errors),
            next_action="上記を解消してから再実行する",
            check=Check.DATA,
        )
        sys.exit(2)
    return planned


def _tracked_names(private_notes: pathlib.Path, names: Iterable[str]) -> list[str]:
    """指定名のうち、gitの追跡対象を含むものだけを返す。

    追跡対象を1件も含まないパスを`git add`へ渡すとpathspec不一致で失敗するため、
    削除済みディレクトリをcommit対象へ含める際の限定に用いる。
    """
    name_list = list(names)
    result = _git_command.run(["ls-files", "-z", "--", *name_list], private_notes, capture_output=True, text=True, check=True)
    assert isinstance(result.stdout, str)
    tracked = {path.split("/", 1)[0] for path in result.stdout.split("\0") if path}
    return [name for name in name_list if name in tracked]


def migrate_legacy_layout(
    private_notes: pathlib.Path,
    *,
    repo_lock_fn: Callable[[pathlib.Path], AbstractContextManager[object]],
    pull_fn: Callable[[pathlib.Path], None],
    commit_fn: Callable[[pathlib.Path, str, Iterable[str]], object],
) -> None:
    """状態配置と旧種別配置を、状態を持つ年月固定配置へ一括移行する。

    全件の衝突・書式を検証してからtypeとstateを補い、旧ディレクトリを除去する。
    Gitリポジトリではロック下のpull後に再判定し、単一commitで保存する。
    版管理しない既存キューはファイルの移行だけを行う。空の旧ディレクトリはcommitを作らず除去する。
    """
    legacy_names = (*_LEGACY_TYPE_DIRECTORIES, *WI_STATES, "editing")
    if not any((private_notes / name).is_dir() for name in legacy_names):
        return
    with repo_lock_fn(private_notes):
        versioned = (private_notes / ".git").exists()
        if versioned:
            pull_fn(private_notes)

        legacy_dirs = [private_notes / name for name in legacy_names if (private_notes / name).is_dir()]
        if not legacy_dirs:
            return
        planned = _plan_legacy_migration(private_notes, legacy_dirs)
        legacy_names = [legacy_dir.name for legacy_dir in legacy_dirs]
        tracked_legacy_names = _tracked_names(private_notes, legacy_names) if versioned else []
        for source, destination, migrated in planned:
            destination.parent.mkdir(parents=True, exist_ok=True)
            write_entry_text(destination, migrated)
            source.unlink()
        for legacy_dir in legacy_dirs:
            shutil.rmtree(legacy_dir)
        count = len(planned)
        if not count and not tracked_legacy_names:
            print(f"旧レイアウトの空ディレクトリを削除した: {private_notes}", file=sys.stderr)
            return
        if versioned:
            commit_fn(
                private_notes,
                f"chore: migrate {count} {'entry' if count == 1 else 'entries'} to flat layout",
                [*(str(destination.relative_to(private_notes)) for _, destination, _ in planned), *tracked_legacy_names],
            )
        print(f"旧レイアウトの{count}件を平坦レイアウトへ移行した: {private_notes}", file=sys.stderr)
