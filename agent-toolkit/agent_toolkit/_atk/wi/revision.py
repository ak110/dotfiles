from __future__ import annotations

import json
import pathlib
import re

from agent_toolkit._atk.wi import entries, layout, sync
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._git import command

_NEXT_READ = "WIの更新を同期し、現行本文と計画・成果を照合してから保存済みの更新版を更新する"


def _error(name: str, reason: str) -> WebInputError:
    return WebInputError(f"{name}: {reason}", next_action=_NEXT_READ)


def _path(private_notes: pathlib.Path, filename: str) -> pathlib.Path:
    path = layout.unique_dated_entry_path(private_notes, filename)
    if path is None:
        candidates = [item for item in layout.iter_entry_paths(private_notes) if item.name == filename]
        if len(candidates) != 1:
            raise _error(filename, "更新版を比較するWIを一意に特定できない")
        return candidates[0]
    return path


def _version(private_notes: pathlib.Path, path: pathlib.Path, ref: str) -> str:
    relative = path.relative_to(private_notes).as_posix()
    revision = command.output(["log", "-1", "--format=%H", ref, "--", relative], private_notes).strip()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise _error(path.name, "保存された更新版を取得できない")
    return revision


def _head(private_notes: pathlib.Path, path: pathlib.Path) -> str:
    relative = path.relative_to(private_notes).as_posix()
    head = command.output(["rev-parse", "HEAD"], private_notes).strip()
    if command.output(["status", "--porcelain", "--untracked-files=all", "--", relative], private_notes):
        raise _error(path.name, "未保存の更新があるため本文と更新版を対応付けられない")
    if command.output(["rev-parse", "HEAD"], private_notes).strip() != head:
        raise _error(path.name, "更新版の取得中に同期結果が変わった")
    return head


def verify(private_notes: pathlib.Path, path: pathlib.Path, expected: str, *, upstream: bool = False) -> None:
    ref = "@{u}" if upstream else _head(private_notes, path)
    if _version(private_notes, path, ref) != expected:
        raise _error(path.name, "着手後に更新されたため、この版の判断を採否に使えない")


def show(private_notes: pathlib.Path, filenames: list[str], *, include_body: bool, expected: str | None) -> None:
    [(_requested, name)] = entries.validate_named_filenames(private_notes, filenames)
    with sync.repo_lock(private_notes):
        sync.pull(private_notes)
        path = _path(private_notes, name)
        head = _head(private_notes, path)
        current = _version(private_notes, path, head)
        if expected is not None and current != expected:
            raise _error(name, "着手後にWIが更新された")
        result = {"wi": name, "revision": current}
        if include_body:
            relative = path.relative_to(private_notes).as_posix()
            result["body"] = command.run(
                ["show", f"{head}:{relative}"], private_notes, check=True, capture_output=True, text=True
            ).stdout
        print(json.dumps(result, ensure_ascii=False))
