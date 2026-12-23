"""処理中から戻った後に、次の一手も待ちも記録されていない未割当のAWIを知らせる。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import pathlib
from collections.abc import Collection, Iterable, MutableMapping

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi.constants import (
    OBSERVATION_KEY,
    WI_ACTIVE_STATES,
    WI_NEXT_STEP_MISSING_KEY,
    WI_STATE_INBOX,
    WI_TYPE_AWI,
    normalized_wi_type,
)
from agent_toolkit._atk.wi.frontmatter import has_merge_branch, parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_path, entry_state_of
from agent_toolkit._common import display_time
lazy from agent_toolkit._atk.wi import listing_candidates

RECORD_NEXT_STEP = (
    "失敗した案と異なる次の一手（なければ切り分け）を決め、`atk wi start-processing <WI>`の後に"
    "`atk wi return-to-inbox <WI> --next-step <文>`で残す。今できるなら割り当てる"
)


def flag(data: MutableMapping[str, object], private_notes: pathlib.Path, now: datetime.datetime) -> None:
    """次の一手を渡さずに処理中から戻すAWIへ印を付ける。  pyfltr: allow-comment

    前の回の次の一手、済んだ依存、過ぎた期限はfrontmatterに残るが、今回の続きを示さないため数えない。
    """
    data.pop(WI_NEXT_STEP_MISSING_KEY, None)
    if normalized_wi_type(data.get("type")) != WI_TYPE_AWI or has_merge_branch(data) or data.get(OBSERVATION_KEY):
        return
    deadline = display_time.parse_aware(data.get("cooldown_until"))
    if deadline is not None and deadline > now.astimezone():
        return
    dependencies = data.get("depends_on")
    if isinstance(dependencies, list) and any(_is_open(private_notes, str(name)) for name in dependencies):
        return
    data[WI_NEXT_STEP_MISSING_KEY] = True


def _is_open(private_notes: pathlib.Path, name: str) -> bool:
    path = entry_path(private_notes, name)
    return path.is_file() and entry_state_of(path) in WI_ACTIVE_STATES


def warn(snapshots: Iterable[listing_candidates.RepositorySnapshot], assigned: Collection[str]) -> None:
    """今着手できて、どのレーンにも割り当てていないAWIについて警告する。  pyfltr: allow-comment"""
    unattended = set()
    for snapshot in snapshots:
        for path, _repo, text, state, _kind in snapshot.candidates:
            if state != WI_STATE_INBOX or path.name in assigned or path.name not in snapshot.readiness.ready:
                continue
            parsed = parse_frontmatter(text)
            if parsed is not None and parsed[0].get(WI_NEXT_STEP_MISSING_KEY) and not has_merge_branch(parsed[0]):
                unattended.add(path.name)
    if unattended:
        outcome.report_warning(
            f"処理中から戻った後に次の一手も待ちもない未割当WIがある: {'、'.join(sorted(unattended))}",
            next_action=RECORD_NEXT_STEP,
            source="unattended-returns",
        )
