"""rebaseで競合したWIのファイルと経緯（`history.md`）を、内容の判断が要らない形だけ合成する。

合成するのは次の形で、ほかは`None`を返して止める。  pyfltr: allow-comment

- 本文と経緯: 片方だけが変えたか、両方が末尾に足しただけ（上流の分、手元の分の順に残す）。
  上流が足したユーザーコメント節は末尾に保つ（節の中へ入った追記は、ユーザーの発話と見分けられない）。
- frontmatter: キーごとに、片方だけが変えたか、両方が同じ値にした。
  未確認の返事の印は、ユーザーの確認と同時に別の側で投稿が増えたら、その投稿がまだ読まれていないため残す。

次の2つは末尾への追記でも止める。並べる順によって、まだ誰も見ていない投稿や追記が処理済みに見えるためである。

- AWI以外（UWIへの回答と返事）の、両方の本文の変更。
- 片方が採否を確定し、もう片方が本文を変えた時。
"""

from __future__ import annotations

import pathlib
import re
from collections.abc import Mapping
from typing import Any

from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.constants import HISTORY_NAME, WI_ACTIVE_STATES, WI_TYPE_AWI, normalized_wi_type
lazy from agent_toolkit._atk.wi import user_comment

_ENTRY = re.compile(r"\d{4}/\d{2}/[^/]+\.md")
_MISSING = object()
_UNCONFIRMED = "unconfirmed_reply"


def merge(path: str, base: str | None, upstream: str, local: str) -> str | None:
    """基点・上流・手元の内容から合成した内容を返す。判断が要る競合と対象外のパスでは`None`を返す。  pyfltr: allow-comment"""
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
    if metadata is None or body is None:
        return None
    if old_body not in (current_body, new_body) and normalized_wi_type(old.get("type")) != WI_TYPE_AWI:
        return None
    if _settles(old, current) and new_body != old_body or _settles(old, new) and current_body != old_body:
        return None
    for confirmed, posted, posted_body in ((current, new, new_body), (new, current, current_body)):
        if _UNCONFIRMED in old and _UNCONFIRMED not in confirmed and _UNCONFIRMED in posted and posted_body != old_body:
            metadata[_UNCONFIRMED] = posted[_UNCONFIRMED]
    return frontmatter.serialize_frontmatter(metadata, body)


def _merge_body(old: str, current: str, new: str) -> str | None:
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
    # 節を足す操作は直前の空行を1つにそろえるため、末尾の空行の違いは上流の追記としない。  # pyfltr: allow-comment
    merged = _merge_text(old, old if head.rstrip() == old.rstrip() else head, new)
    return None if merged is None else f"{merged.rstrip()}\n\n{comment}"


def _settles(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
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
