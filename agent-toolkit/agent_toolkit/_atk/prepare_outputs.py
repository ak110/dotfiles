from __future__ import annotations

import ntpath
import pathlib
import stat
from collections.abc import Iterable
from typing import Any, Literal

from agent_toolkit._common.rejection import Check

type FileKind = Literal["link", "junction", "directory", "file", "special"]


def relative_path(raw: str) -> pathlib.Path:
    windows = pathlib.PureWindowsPath(raw)
    posix = pathlib.PurePosixPath(raw)
    if (
        not posix.parts
        or posix.is_absolute()
        or windows.anchor
        or any(part.casefold() in {"..", ".git"} for part in posix.parts)
        or any(character in raw for character in ("\\", ":", "\0"))
        or any(p.rstrip(" .") != p or ntpath.isreserved(p) for p in posix.parts)
    ):
        raise ValueError(Check.DATA.explain(f"prepare_outputsはworktree内の相対パスで指定する: {raw!r}"))
    return pathlib.Path(*posix.parts)


def _kind(path: pathlib.Path) -> FileKind:
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        return "link"
    if path.is_junction():
        return "junction"
    if stat.S_ISDIR(mode):
        return "directory"
    return "file" if stat.S_ISREG(mode) else "special"


def absent_roots(worktree: pathlib.Path, raw_roots: Iterable[str]) -> list[pathlib.Path]:
    roots = []
    for raw in raw_roots:
        relative = relative_path(raw)
        path = worktree
        for part in relative.parts:
            path /= part
            try:
                if _kind(path) != "directory":
                    break
            except FileNotFoundError:
                roots.append(relative)
                break
            except OSError:
                break
            try:
                (path / ".git").lstat()
            except FileNotFoundError:
                continue
            except OSError:
                break
            else:
                break
    return roots


def compact(record: dict[str, Any]) -> None:
    """準備で新しくできた宣言先だけを登録に残す。  pyfltr: allow-comment

    旧い版の登録は、宣言先の全部と、準備の前になかった宣言先の全ファイルの一覧を持つ。
    """
    outputs = record.get("prepare_outputs")
    if isinstance(outputs, dict) and isinstance(outputs.get("roots"), list) and isinstance(outputs.get("entries"), dict):
        entries = outputs["entries"]
        created = [raw for raw in outputs["roots"] if any(name == raw or name.startswith(f"{raw}/") for name in entries)]
        record["prepare_outputs"] = {"roots": created}


def recorded_roots(record: dict[str, Any]) -> list[pathlib.Path]:
    compact(record)
    outputs = record.get("prepare_outputs")
    if outputs is None or not record.get("ready"):
        return []
    roots = outputs.get("roots") if isinstance(outputs, dict) else None
    if not isinstance(roots, list) or not all(isinstance(raw, str) for raw in roots):
        raise ValueError(Check.DATA.explain("準備出力の所有記録を確認できない"))
    return [relative_path(raw) for raw in roots]


def siblings(worktree: pathlib.Path, status_path: pathlib.Path, roots: list[pathlib.Path]) -> set[pathlib.Path]:
    # Gitが出力と兄弟を同じディレクトリにまとめても、兄弟は準備の所有ではない。  # pyfltr: allow-comment
    ancestors = {parent for root in roots for parent in root.parents if parent.is_relative_to(status_path)}
    blocked: set[pathlib.Path] = set()
    pending = [status_path]
    while pending:
        relative = pending.pop()
        path = worktree / relative
        try:
            if _kind(path) != "directory":
                blocked.add(relative)
                continue
            for child in path.iterdir():
                child_relative = child.relative_to(worktree)
                if child_relative in ancestors:
                    pending.append(child_relative)
                elif child_relative not in roots:
                    blocked.add(child_relative)
        except OSError:
            blocked.add(relative)
    return blocked
