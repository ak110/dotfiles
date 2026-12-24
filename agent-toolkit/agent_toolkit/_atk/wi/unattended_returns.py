"""処理中から戻った後に、次の一手も待ちも記録されていない未割当のAWIを知らせる。  pyfltr: allow-comment"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi.constants import WI_NEXT_STEP_MISSING_KEY, WI_STATE_INBOX
from agent_toolkit._atk.wi.frontmatter import has_merge_branch, parse_frontmatter
lazy from agent_toolkit._atk.wi import listing_candidates

RECORD_NEXT_STEP = (
    "失敗した案と異なる次の一手（なければ切り分け）を決め、`atk wi start-processing <WI>`の後に"
    "`atk wi return-to-inbox <WI> --next-step <文>`で残す。今できるなら割り当てる"
)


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
