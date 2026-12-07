from __future__ import annotations

import json
import pathlib
import re

from agent_toolkit._atk.wi import entries, layout, sync
from agent_toolkit._atk.wi.constants import WI_LEASE_KEY
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import wi_layout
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


def _content(private_notes: pathlib.Path, name: str, revision: str) -> str | None:
    """版の時点のWIの内容を返す。状態の移動でディレクトリが変わるため、その版の木からファイル名で探す。pyfltr: allow-comment"""
    listed = command.run(
        ["ls-tree", "-r", "-z", "--name-only", revision], private_notes, check=False, capture_output=True, text=True
    )
    paths = [path for path in listed.stdout.split("\0") if path.rsplit("/", 1)[-1] == name] if listed.returncode == 0 else []
    if len(paths) != 1:
        return None
    shown = command.run(["show", f"{revision}:{paths[0]}"], private_notes, check=False, capture_output=True, text=True)
    return shown.stdout if shown.returncode == 0 else None


def _requirement(text: str | None) -> tuple[dict[str, object], str] | None:
    parsed = parse_frontmatter(text) if text is not None else None
    if parsed is None:
        return None
    metadata, body = parsed
    return {key: value for key, value in metadata.items() if key != WI_LEASE_KEY}, body


def _same_requirement(private_notes: pathlib.Path, name: str, expected: str, current: str) -> bool:
    """着手時の版と現在の版で、リースを除くfrontmatterの値と本文が同じかを返す。  pyfltr: allow-comment

    版は最後に変えたcommitであり、リースの延長（値を変えない表記の書き戻しを伴う）でも変わる。
    照合の目的は着手後の要求の変化の検出なので、要求を表す値と本文だけを比べる。
    """
    before = _requirement(_content(private_notes, name, expected))
    return before is not None and before == _requirement(_content(private_notes, name, current))


def _ensure_saved(private_notes: pathlib.Path, path: pathlib.Path) -> None:
    relative = path.relative_to(private_notes).as_posix()
    if command.output(["status", "--porcelain", "--untracked-files=all", "--", relative], private_notes):
        raise _error(path.name, "未保存の更新があるため本文と更新版を対応付けられない")


def _head(private_notes: pathlib.Path, path: pathlib.Path) -> str:
    head = command.output(["rev-parse", "HEAD"], private_notes).strip()
    _ensure_saved(private_notes, path)
    if command.output(["rev-parse", "HEAD"], private_notes).strip() != head:
        raise _error(path.name, "更新版の取得中に同期結果が変わった")
    return head


def verify(private_notes: pathlib.Path, path: pathlib.Path, expected: str, *, upstream: bool = False) -> None:
    ref = "@{u}" if upstream else _head(private_notes, path)
    current = _version(private_notes, path, ref)
    if current != expected and not _same_requirement(private_notes, path.name, expected, current):
        raise _error(path.name, "着手後に更新されたため、更新前の本文に対する判断を採否に使えない")


def show(private_notes: pathlib.Path, filenames: list[str], *, include_body: bool, expected: str | None) -> None:
    [(_requested, name)] = entries.validate_named_filenames(private_notes, filenames)
    with sync.repo_lock(private_notes):
        sync.pull_remote(private_notes)
        path = _path(private_notes, name)
        head = _head(private_notes, path)
        current = _version(private_notes, path, head)
        if expected is not None and current != expected and not _same_requirement(private_notes, name, expected, current):
            raise _error(name, "着手後にWIが更新された")
        result = {"wi": name, "revision": current}
        if include_body:
            relative = path.relative_to(private_notes).as_posix()
            result["body"] = command.run(
                ["show", f"{head}:{relative}"], private_notes, check=True, capture_output=True, text=True
            ).stdout
        print(json.dumps(result, ensure_ascii=False))


def check_many(private_notes: pathlib.Path, expected_json: str) -> None:
    expected = json.loads(expected_json)
    if (
        not isinstance(expected, dict)
        or not expected
        or any(
            not wi_layout.DATED_NAME.fullmatch(name)
            or not isinstance(revision, str)
            or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision)
            for name, revision in expected.items()
        )
    ):
        raise ValueError("--expect-revisionsにはWIファイル名と完全な更新版の対応をJSONで指定する")
    with sync.repo_lock(private_notes):
        sync.pull_remote(private_notes)
        head = command.output(["rev-parse", "HEAD"], private_notes).strip()
        changed = []
        for name, revision in expected.items():
            path = _path(private_notes, name)
            _ensure_saved(private_notes, path)
            current = _version(private_notes, path, head)
            if current != revision and not _same_requirement(private_notes, name, revision, current):
                changed.append(name)
        if command.output(["rev-parse", "HEAD"], private_notes).strip() != head:
            raise _error("・".join(expected), "更新版の取得中に同期結果が変わった")
        if changed:
            raise _error("・".join(changed), "着手後にWIが更新された")
    print(json.dumps({"revisions": expected}, ensure_ascii=False))
