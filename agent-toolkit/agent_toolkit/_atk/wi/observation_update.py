from __future__ import annotations

import pathlib
import subprocess
from collections.abc import Iterator

from agent_toolkit._atk.wi import frontmatter, observation_record, user_comment
from agent_toolkit._atk.wi.constants import OBSERVATION_ONLY_RESUME_LINE
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._git import command as git

_REIMPLEMENT = "- 再開区分: 再実装へ戻す"
_RESULTS = "## 処理結果"


def _reject(path: pathlib.Path, version: str, region: str) -> WebInputError:
    return WebInputError(
        f"再開記録の更新範囲を確定できない: {path}（バージョン: {version}、範囲: {region}）",
        next_action=(
            f"`atk wi show {path.name} --skip-pull`で現行本文を読み、"
            f"該当パスの`git log -p`と親子blobで独立結果の境界を確認する。未確定のまま再試行しない"
        ),
    )


def _content(raw: bytes) -> str:
    parsed = frontmatter.parse_frontmatter(frontmatter.decode_entry_text(raw))
    if parsed is None:
        raise ValueError("frontmatter")
    return parsed[1]


def _blob(notes: pathlib.Path, revision: str, relative: str) -> bytes:
    return git.run(["show", f"{revision}:{relative}"], notes, capture_output=True, check=True, timeout=5).stdout


def _history(notes: pathlib.Path, path: pathlib.Path, snapshot: bytes) -> Iterator[tuple[str, str]]:
    relative = path.relative_to(notes).as_posix()
    head = git.run(["rev-parse", "HEAD"], notes, capture_output=True, check=True, text=True, timeout=5).stdout.strip()
    if _blob(notes, head, relative) != snapshot:
        raise _reject(path, head, "保存スナップショットとHEADのblob")
    revisions = git.run(
        ["log", "--first-parent", "--format=%H", head, "--", relative],
        notes,
        capture_output=True,
        check=True,
        text=True,
        timeout=5,
    ).stdout.splitlines()
    for revision in revisions:
        yield revision, _content(_blob(notes, revision, relative))


def _block(text: str, section: observation_record.Section) -> list[str]:
    lines = text.split("\n")[section.start : section.stop]
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _old_append(parent: str, child: str, block: list[str]) -> bool:
    before, comment = user_comment.split_before_user_comment(parent)
    _after, after_comment = user_comment.split_before_user_comment(child)
    if comment != after_comment or not block:
        return False
    core = block[1:]
    mode = next((line for line in core if line.strip()), "")
    if mode not in {OBSERVATION_ONLY_RESUME_LINE, _REIMPLEMENT}:
        return False
    has_results = any(section.heading == observation_record.RESULTS for section in observation_record.sections(before))
    expected = before + ("" if has_results else "\n\n" + _RESULTS) + "\n\n" + "\n".join(block)
    if comment:
        return child in {expected + "\n\n" + comment, expected + "\n\n\n" + comment}
    return child.rstrip("\n") == expected.rstrip("\n")


def _legacy_widths(notes: pathlib.Path, path: pathlib.Path, snapshot: bytes, indices: set[int]) -> dict[int, int]:
    region = "旧記録と見出しなしの独立結果"
    version = "未取得"
    result: dict[int, int] = {}
    previous: tuple[str, str] | None = None
    try:
        for current in _history(notes, path, snapshot):
            if previous is None:
                previous = current
                continue
            version, child = previous
            _parent_version, parent = current
            old_records, new_records = observation_record.records(parent), observation_record.records(child)
            for index in indices - result.keys():
                child_block = _block(child, new_records[index])
                if index < len(old_records):
                    parent_block = _block(parent, old_records[index])
                    if child_block[: len(parent_block)] != parent_block or (
                        len(child_block) > len(parent_block) and child_block[len(parent_block)].strip()
                    ):
                        raise _reject(path, version, region)
                    continue
                if (
                    index != len(old_records)
                    or len(new_records) != len(old_records) + 1
                    or not _old_append(parent, child, child_block)
                ):
                    raise _reject(path, version, region)
                result[index] = len(child_block)
            if result.keys() == indices:
                return result
            previous = current
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise _reject(path, version, region) from error
    raise _reject(path, version, region)


def replacement(notes: pathlib.Path, path: pathlib.Path, snapshot: bytes, record: str) -> bytes:
    source = snapshot.decode("utf-8")
    user_comment.split_before_user_comment(source)
    old = observation_record.records(source)
    if any(len(section.boundaries) > 1 for section in old):
        raise _reject(path, "現行本文", "専用の終端が複数ある")
    legacy = {index for index, section in enumerate(old) if not section.boundaries}
    widths = _legacy_widths(notes, path, snapshot, legacy) if legacy else {}
    lines = observation_record.line_segments(source)
    for index in range(len(old) - 1, -1, -1):
        section = old[index]
        end = section.boundaries[0] + 1 if section.boundaries else section.start + widths[index]
        del lines[section.start : end]
    current = "".join(lines)
    before, comment = user_comment.split_before_user_comment(current)
    heads = observation_record.sections(before)
    results = next((section.start for section in heads if section.heading == observation_record.RESULTS), None)
    if results is None:
        before += "\n\n" + _RESULTS + "\n\n"
        results = len(observation_record.line_segments(before)) - 2
    independent = [section for section in heads if section.start < results]
    boundary = next((section for section in independent if section.heading == "反映内容と反映先"), None)
    if boundary is None and independent:
        boundary = independent[0]
    lines = observation_record.line_segments(before)
    at = boundary.start if boundary else results
    lines.insert(at, f"{record}\n{observation_record.END}\n")
    candidate = "".join(lines) + comment
    saved = observation_record.records(candidate)
    if (
        len(saved) != 1
        or len(saved[0].boundaries) != 1
        or observation_record.latest_lines(candidate) != (record.split("\n")[1:])
    ):
        raise _reject(path, "生成候補", "正式な見出しと終端")
    return candidate.encode("utf-8")
