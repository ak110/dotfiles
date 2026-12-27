"""合成できない形で両側が変えたWIについて、残すバージョンを1つ選ぶ。ほかのバージョンは、同じWIの添付（写し）に残す。

1件の競合で止めると、そのホストの全てのWIの保存と送信が止まる。
自動で並べると、まだ誰も見ていない投稿や追記が処理済みに見えるため、残すバージョンには採否を確定していない方を選び、
写しが残る間は採否の確定を断る。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi import frontmatter, user_comment, uwi_thread
from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check

_COPY = re.compile(r"conflict-[0-9a-f]{12}(?:\.md|-.+)")
_RESULT_TIME = re.compile(r"^- 処理日時: .*$", re.MULTILINE)
_APPROVAL = "operation_approval"


@dataclasses.dataclass(frozen=True)
class _Version:
    data: bytes
    metadata: dict[str, Any]
    body: str

    @property
    def active(self) -> bool:
        return self.metadata.get("state") in WI_ACTIVE_STATES

    def user_posts(self) -> set[str]:
        thread = uwi_thread.parse_or_none(self.body) if uwi_thread.is_thread(self.body) else None
        return set() if thread is None else {post.id for post in thread.posts if post.is_user}

    @property
    def user_comment(self) -> str | None:
        try:
            return user_comment.extract_user_comment(self.body)
        except user_comment.UserCommentError:
            return None

    def closed_content(self) -> tuple[dict[str, Any], str] | None:
        if self.active:
            return None
        metadata = {key: value for key, value in self.metadata.items() if key != "adopted_at"}
        return metadata, _RESULT_TIME.sub("", self.body)


def _version(data: bytes | None) -> _Version | None:
    try:
        parsed = None if data is None else frontmatter.parse_frontmatter(frontmatter.decode_entry_text(data))
    except UnicodeDecodeError:
        return None
    return None if data is None or parsed is None or "state" not in parsed[0] else _Version(data, *parsed)


def same_result(upstream: bytes, local: bytes) -> bool:
    sides = [_version(data) for data in (upstream, local)]
    contents = [None if side is None else side.closed_content() for side in sides]
    return contents[0] is not None and contents[0] == contents[1]


def choose(base: bytes | None, upstream: bytes, local: bytes) -> bytes:
    """片方を読めない時と採否が食い違う時は、どちらも相手の変更を見ずに終えている可能性があるため、終える前の基点へ戻す。
    pyfltr: allow-comment(判断の理由)
    """
    old, current, new = (_version(data) for data in (base, upstream, local))
    comparable = current is not None and new is not None
    if comparable and (current.active or new.active or current.metadata["state"] == new.metadata["state"]):
        seen = set() if old is None else old.user_posts()
        known = {None, None if old is None else old.user_comment}
        kept = max(
            (current, new),
            key=lambda side: (
                side.active,
                bool(side.user_posts() - seen - (new if side is current else current).user_posts()),
                uwi_thread.has_unconfirmed_reply(side.metadata),
                side.user_comment not in known | {(new if side is current else current).user_comment},
            ),
        )
    elif old is not None and old.active:
        kept = old
    else:
        kept = current or new
        if kept is None:
            return upstream
    approval = _strictest(kept, [side for side in (current, new) if side is not None and side is not kept])
    if approval == kept.metadata.get(_APPROVAL):
        return kept.data
    return frontmatter.serialize_frontmatter(kept.metadata | {_APPROVAL: approval}, kept.body).encode()


def _strictest(kept: _Version, others: Iterable[_Version]) -> object:
    """別の場所で使ったか取り消した承認を、有効なまま残さない。 pyfltr: allow-comment(判断の理由)"""
    result = kept.metadata.get(_APPROVAL)
    for other in others:
        approval = other.metadata.get(_APPROVAL)
        if not isinstance(result, Mapping) or not isinstance(approval, Mapping) or result.get("state") != "approved":
            continue
        if approval.get("state") != "approved" or _remaining(approval) < _remaining(result):
            result = approval
    return result


def _remaining(approval: Mapping[str, Any]) -> int:
    value = str(approval.get("remaining", ""))
    return int(value) if value.isdecimal() else 0


def copy_path(stem: str, oid: str, name: str | None = None) -> str:
    return f"attachments/{stem}/conflict-{oid[:12]}" + (".md" if name is None else f"-{name[-100:]}")


def is_copy(path: str) -> bool:
    return _COPY.fullmatch(path.rsplit("/", 1)[-1]) is not None


def pending(notes: Path, filename: str) -> list[str]:
    folder = notes / "attachments" / filename.removesuffix(".md")
    # 一覧はWIごとに呼ぶため、添付のないWIでディレクトリを読まない。 pyfltr: allow-comment(判断の理由)
    return sorted(path.name for path in folder.glob("conflict-*") if is_copy(path.name)) if folder.is_dir() else []


def next_action(filename: str, copies: Iterable[str] = ()) -> str:
    action = (
        f"`atk wi show {filename}`の本文と添付の写しを比べ、写しから必要な内容を"
        "`atk wi edit`（UWIは`atk wi reply`）で本文へ足してから、"
        f"`atk wi detach {filename} <写しの名前>`で写しだけを外す"
    )
    if any(name.endswith("-deleted.md") for name in copies):
        action += "。`-deleted.md`は削除前のWIの写しで、WIが要らなければもう一度消す"
    return action


def warn_pending(notes: Path, filename: str) -> None:
    if copies := pending(notes, filename):
        outcome.report_warning(
            f"{filename}には変更の写しが添付されている: {'、'.join(copies)}",
            next_action=next_action(filename, copies),
        )


def reject_closing(path: Path) -> None:
    if copies := pending(path.parents[2], path.name):
        raise WebInputError(
            Check.DATA.explain(f"{path.name}には変更の写しが添付されているため、採否を確定できない: " + "、".join(copies)),
            next_action=f"{next_action(path.name, copies)}。その後に同じ操作をやり直す",
        )
