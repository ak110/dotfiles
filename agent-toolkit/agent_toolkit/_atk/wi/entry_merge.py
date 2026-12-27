"""両側で変わったWIのファイルと経緯（`history.md`）を、内容の判断が要らない形だけ合成する。

合成するのは次の形で、ほかは`None`を返す（残すバージョンは`conflict_copy.py`が決める）。

- 本文と経緯: 片方だけが変えたか、両方が末尾に足しただけか（上流の分、手元の分の順に残す）、離れた行を変えた。
  上流が足したユーザーコメント節は末尾に保つ（節の中へ入った追記は、ユーザーの発話と見分けられない）。
  閉じていないコードブロックの後ろに入って読めなくなる時は、合成しない。
- frontmatter: キーごとに、片方だけが変えたか、両方が同じ値にした。
  未確認の返事の印は、ユーザーの確認と同時に別の側で投稿が増えたら、その投稿がまだ読まれていないため残す。

次の2つは、Gitが行の単位で競合としない形でも合成しない。まだ誰も見ていない投稿や追記が処理済みに見えるためである。

- AWI以外（UWIへの回答と返事）の、両方の本文の変更。
- 片方が採否を確定し、もう片方が本文を変えた時。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import pathlib
import re
import tempfile
from collections.abc import Mapping
from typing import Any

from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.constants import HISTORY_NAME, WI_ACTIVE_STATES, WI_TYPE_AWI, normalized_wi_type
from agent_toolkit._git import command as git
lazy from agent_toolkit._atk.wi import user_comment

_ENTRY = re.compile(r"\d{4}/\d{2}/[^/]+\.md")
_MISSING = object()
_UNCONFIRMED = "unconfirmed_reply"


def merge(path: str, base: str | None, upstream: str, local: str) -> str | None:
    if _ENTRY.fullmatch(path):
        return None if base is None else _merge_entry(base, upstream, local)
    parts = pathlib.PurePosixPath(path).parts
    if len(parts) == 3 and parts[0] == "attachments" and parts[2] == HISTORY_NAME:
        return _merge_text(base or "", upstream, local)
    return None


def _merge_entry(base: str, upstream: str, local: str) -> str | None:
    parsed = [frontmatter.parse_frontmatter(text) for text in (base, upstream, local)]
    if parsed[0] is None or parsed[1] is None or parsed[2] is None:
        return None
    (old, old_body), (current, current_body), (new, new_body) = parsed[0], parsed[1], parsed[2]
    metadata = _merge_metadata(old, current, new)
    body = _merge_body(old_body, current_body, new_body)
    if metadata is None or body is None or _hides_user_comment(old_body, current_body, new_body, body):
        return None
    if old_body not in (current_body, new_body) and normalized_wi_type(old.get("type")) != WI_TYPE_AWI:
        return None
    if settles(old, current) and new_body != old_body or settles(old, new) and current_body != old_body:
        return None
    for confirmed, posted, posted_body in ((current, new, new_body), (new, current, current_body)):
        if _UNCONFIRMED in old and _UNCONFIRMED not in confirmed and _UNCONFIRMED in posted and posted_body != old_body:
            metadata[_UNCONFIRMED] = posted[_UNCONFIRMED]
    return frontmatter.serialize_frontmatter(metadata, body)


def _hides_user_comment(old: str, current: str, new: str, merged: str) -> bool:
    try:
        before, theirs, ours, kept = (user_comment.extract_user_comment(text) for text in (old, current, new, merged))
    except user_comment.UserCommentError:
        return False
    return kept is None and (ours if theirs == before else theirs) is not None


def _merge_body(old: str, current: str, new: str) -> str | None:
    merged = _join_appended(old, current, new)
    return merge_lines(old, current, new) if merged is None else merged


def merge_lines(old: str, current: str, new: str) -> str | None:
    with tempfile.TemporaryDirectory() as directory:
        names = ("current", "old", "new")
        for name, text in zip(names, (current, old, new), strict=True):
            (pathlib.Path(directory) / name).write_bytes(text.encode())
        result = git.run(["merge-file", "--stdout", "--quiet", *names], directory, capture_output=True)
    return None if result.returncode else result.stdout.decode()


def _join_appended(old: str, current: str, new: str) -> str | None:
    if new in (old, current) or current == old:
        return _merge_text(old, current, new)
    try:
        (head, comment), (_, kept) = (user_comment.split_before_user_comment(text) for text in (current, old))
    except user_comment.UserCommentError:
        return None
    if not comment or kept:
        return _merge_text(old, current, new)
    if not new.startswith(old) or user_comment.has_reserved_heading(new):
        return None
    merged = _merge_text(old, old if head.rstrip() == old.rstrip() else head, new)
    return None if merged is None else f"{merged.rstrip()}\n\n{comment}"


def settles(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    return old.get("state") in WI_ACTIVE_STATES and new.get("state") not in WI_ACTIVE_STATES


def _merge_metadata(old: Mapping[str, Any], current: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any] | None:
    merged = dict(current)
    for key in dict.fromkeys((*old, *new)):
        before, theirs, ours = (values.get(key, _MISSING) for values in (old, new, current))
        if theirs in (before, ours):
            continue
        if ours != before:
            return None
        if theirs is _MISSING:
            merged.pop(key, None)
        else:
            merged[key] = theirs
    return merged


def _merge_text(old: str, current: str, new: str) -> str | None:
    if new in (old, current):
        return current
    if current == old:
        return new
    if not (current.startswith(old) and new.startswith(old)):
        return None
    added = new[len(old) :]
    if old and not old.endswith("\n") and not (added.startswith("\n") and current[len(old) :].startswith("\n")):
        return None
    separator = "" if current.endswith("\n") or added.startswith("\n") else "\n"
    return current + separator + added
