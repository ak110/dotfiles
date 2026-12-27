from __future__ import annotations

import datetime
import json
import pathlib
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._atk.wi import constants, frontmatter, layout, uwi_thread
from agent_toolkit._common import json_lines


def _parse_iso(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=datetime.UTC)
    return parsed


def _in_window(
    moment: datetime.datetime | None,
    *,
    since: datetime.datetime | None,
    until: datetime.datetime | None,
) -> bool:
    if moment is None:
        return False
    if since is not None and moment < since:
        return False
    return not (until is not None and moment > until)


def _sessions_from_prepared(prepared: Iterable[Mapping[str, Any]]) -> dict[str, set[str]]:
    by_wi: dict[str, set[str]] = {}
    for item in prepared:
        session_id = str(item.get("session_id") or "").strip()
        candidates_path = item.get("candidates_path")
        if not session_id or not isinstance(candidates_path, str):
            continue
        source = pathlib.Path(candidates_path).parent / "bundle" / "candidates.jsonl"
        if not source.is_file():
            continue
        try:
            lines = json_lines.split_lines(source.read_text(encoding="utf-8"))
        except OSError, UnicodeError:
            continue
        for raw in lines:
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            wi_file = row.get("wi_file")
            if isinstance(wi_file, str) and wi_file:
                by_wi.setdefault(wi_file, set()).add(session_id)
    return by_wi


def format_thread(thread: uwi_thread.Thread) -> str:
    blocks: list[str] = []
    for post in thread.posts:
        header = f"[{post.author}/{post.kind} {post.at}]"
        parts = [header]
        if post.question:
            parts.append(post.question)
        if post.body.strip():
            parts.append(post.body.strip())
        blocks.append("\n".join(parts))
    return "\n\n".join(blocks)


def collect(
    notes: pathlib.Path,
    *,
    since: datetime.datetime | None,
    until: datetime.datetime | None,
    prepared: Iterable[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    if not notes.is_dir():
        return []
    prepared_sessions = _sessions_from_prepared(prepared)
    results: list[dict[str, Any]] = []
    for path in layout.iter_entry_paths(notes):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            continue
        parsed = frontmatter.parse_frontmatter(text)
        if parsed is None:
            continue
        metadata, body = parsed
        if constants.normalized_wi_type(metadata.get("type")) != constants.WI_TYPE_UWI:
            continue
        thread = uwi_thread.parse_or_none(body)
        if thread is None:
            continue
        user_posts = [post for post in thread.posts if post.is_user]
        if not user_posts:
            continue
        agent_replies = [post for post in thread.posts if post.is_agent and post.kind == uwi_thread.KIND_REPLY]
        sessions: set[str] = set(prepared_sessions.get(path.name, ()))
        if isinstance(submitter := metadata.get("submitter_session"), str) and submitter.strip():
            sessions.add(submitter.strip())
        owner = metadata.get("owner")
        if isinstance(owner, Mapping) and isinstance(owner_session := owner.get("session"), str) and owner_session.strip():
            sessions.add(owner_session.strip())
        multi_session = len(sessions) >= 2
        multi_round = len(user_posts) >= 2 or len(agent_replies) >= 1
        if not (multi_session or multi_round):
            continue
        activity_times = [
            *(_parse_iso(post.at) for post in user_posts),
            *(_parse_iso(post.at) for post in thread.posts if post.kind == uwi_thread.KIND_CLOSING),
            _parse_iso(metadata.get("adopted_at")),
            _parse_iso(metadata.get("rejected_at")),
        ]
        if not any(_in_window(moment, since=since, until=until) for moment in activity_times):
            continue
        results.append(
            {
                "wi_file": path.name,
                "state": layout.entry_state_of(path, text),
                "target_repo": str(metadata.get("target_repo") or "不明"),
                "title": thread.title,
                "rounds": len(user_posts),
                "sessions": sorted(sessions),
                "transcript": format_thread(thread),
            }
        )
    return results
