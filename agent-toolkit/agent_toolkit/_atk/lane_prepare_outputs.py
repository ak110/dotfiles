from __future__ import annotations

import hashlib
import ntpath
import os
import pathlib
import stat
from collections.abc import Iterable, Mapping
from typing import Literal

from agent_toolkit._common.rejection import Check

type FileKind = Literal["link", "junction", "directory", "file", "special"]
type Fingerprint = tuple[FileKind, str]
type Inventory = dict[pathlib.Path, Fingerprint]

_DIRECTORY = ("directory", "")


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


def _fingerprint(path: pathlib.Path, kind: FileKind) -> Fingerprint:
    if kind in {"link", "junction"}:
        return kind, os.readlink(path)
    if kind == "file":
        with path.open("rb") as stream:
            return kind, hashlib.file_digest(stream, "sha256").hexdigest()
    return kind, ""


def _nested_git_marker(children: list[pathlib.Path]) -> pathlib.Path | None:
    by_name = {child.name.casefold(): child for child in children}
    if ".git" in by_name:
        return by_name[".git"]
    if {"head", "objects", "refs"} <= by_name.keys():
        return by_name["head"]
    return None


def _observe(
    worktree: pathlib.Path, roots: Iterable[pathlib.Path], *, expected: Mapping[pathlib.Path, tuple[str, str]] | None = None
) -> tuple[Inventory, set[pathlib.Path]]:
    entries: Inventory = {}
    blocked: set[pathlib.Path] = set()
    visited: set[pathlib.Path] = set()
    for root in roots:
        # 宣言先への途中にあるリンクや別リポジトリをたどらない。  # pyfltr: allow-comment
        for parent in reversed(root.parents):
            if parent == pathlib.Path(".") or parent in visited and entries.get(parent) == _DIRECTORY:
                continue
            try:
                path = worktree / parent
                if _kind(path) != "directory":
                    blocked.add(parent)
                    break
                if nested := _nested_git_marker(list(path.iterdir())):
                    blocked.add(nested.relative_to(worktree))
                    break
            except FileNotFoundError:
                break
            except OSError:
                blocked.add(parent)
                break
        else:
            pending = [root]
            while pending:
                relative = pending.pop()
                if relative in visited:
                    continue
                visited.add(relative)
                path = worktree / relative
                try:
                    kind = _kind(path)
                    if kind == "directory":
                        children = list(path.iterdir())
                        if nested := _nested_git_marker(children):
                            blocked.add(nested.relative_to(worktree))
                            continue
                        pending.extend(child.relative_to(worktree) for child in children)
                    if kind == "special" or (expected is not None and expected.get(relative, ("", ""))[0] != kind):
                        blocked.add(relative)
                        continue
                    entries[relative] = _fingerprint(path, kind)
                except FileNotFoundError:
                    continue
                except OSError:
                    blocked.add(relative)
    return entries, blocked


def capture(worktree: pathlib.Path, roots: Iterable[pathlib.Path]) -> dict[str, Fingerprint]:
    entries, _blocked = _observe(worktree, roots)
    return {path.as_posix(): value for path, value in sorted(entries.items())}


def _inside_link(worktree: pathlib.Path, link: pathlib.Path, entries: Inventory, parents: set[pathlib.Path]) -> bool:
    # resolve()で範囲外を読まず、照合済みの構成だけからリンクの結末を求める。  # pyfltr: allow-comment
    pending = [link.name]
    current = link.parent
    links = 0
    while pending:
        part = pending.pop()
        if part == "..":
            if current == pathlib.Path("."):
                return False
            current = current.parent
            continue
        current /= part
        kind, target = entries.get(current, ("", ""))
        if kind in {"link", "junction"}:
            links += 1
            if links > 40:
                return False
            target_path = pathlib.Path(target)
            if target_path.is_absolute():
                if os.name == "nt" and target.startswith("\\\\?\\"):
                    target_path = pathlib.Path(target[4:])
                if not target_path.is_relative_to(worktree):
                    return False
                target_path = target_path.relative_to(worktree)
                current = pathlib.Path(".")
            elif target_path.anchor:
                return False
            else:
                current = current.parent
            pending.extend(reversed(target_path.parts))
        elif kind != "directory" and (pending or not kind) and current not in parents:
            return False
    return current in entries and entries[current][0] in {"file", "directory"}


def compare(
    worktree: pathlib.Path, roots: list[pathlib.Path], recorded: dict[str, list[str]]
) -> tuple[Inventory, set[pathlib.Path]]:
    if not isinstance(recorded, dict) or any(
        not isinstance(value, (list, tuple)) or len(value) != 2 or not all(isinstance(part, str) for part in value)
        for value in recorded.values()
    ):
        raise ValueError(Check.DATA.explain("準備出力の照合記録を確認できない"))
    expected = {pathlib.Path(raw): (value[0], value[1]) for raw, value in recorded.items()}
    inventory, blocked = _observe(worktree, roots, expected=expected)
    known = {path: value for path, value in inventory.items() if value == expected[path]}
    parents = {parent for path in known for parent in path.parents}
    blocked.update(inventory.keys() - known.keys())
    blocked.update(
        path
        for path, (kind, _) in known.items()
        if kind in {"link", "junction"} and not _inside_link(worktree, path, known, parents)
    )
    return known, blocked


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


def remove_untracked(worktree: pathlib.Path, paths: list[pathlib.Path], known: Inventory) -> None:
    verified, blocked = _observe(worktree, paths, expected=known)
    for path in paths:
        observed = verified.get(path)
        if observed is None or observed == _DIRECTORY or observed != known.get(path):
            blocked.add(path)
    if blocked:
        raise ValueError(
            Check.DATA.explain(
                "準備出力と照合できない未追跡ファイルがある: " + ", ".join(p.as_posix() for p in sorted(blocked))
            )
        )
    for relative in paths:
        path = worktree / relative
        if known[relative][0] == "junction":
            path.rmdir()
        else:
            path.unlink()
