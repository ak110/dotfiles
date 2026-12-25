"""残った子を結果を渡す時点の担当のDBで数え、会話の中の追跡（`unobservedSessions`）では数えない。
追跡の印は受け取った後も残り、2026年12月25日のeuryaleでは293組のうち132組が受け取り済みで、案内が処置されなかった。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

from agent_toolkit._agents_server import result_projection, state
from agent_toolkit._common import agents_db
from agent_toolkit._common.output_policy import guidance_variant
lazy from agent_toolkit._agents_server import resume_waits


def of(result: Mapping[str, Any], parent: object, state_root: pathlib.Path | None = None) -> list[dict[str, Any]]:
    if (
        not isinstance(parent, str)
        or not agents_db.is_agent_id(parent)
        or result.get("status") not in state.TERMINAL_STATUSES
        # 交代した担当の子は後任が受け取る。 pyfltr: allow-comment(判断の理由)
        or result_projection.has_context_handoff(result.get("agent_message"))
    ):
        return []
    return agents_db.unsettled_children(parent, state_root)


def with_guidance(result: dict[str, Any], parent: object, children: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    result = _without_tracked_agents(result)
    if not children:
        return result
    listed = "、".join(f"{child.get('label') or '名前なし'}（{child['session_id']}、{child['status']}）" for child in children)
    # 送達に失敗した結果の固有の案内は、再開を確かめる前の追送を禁じている。 pyfltr: allow-comment(判断の理由)
    delivery_failed = result_projection.child_completion_next_action(result) is not None
    text = guidance_variant("unobserved_children_names" if delivery_failed else "unobserved_children")
    return result_projection.append_result_next_action(result, text.format(children=listed, parent=parent))


def _without_tracked_agents(result: dict[str, Any]) -> dict[str, Any]:
    error = result.get("error")
    if not isinstance(error, dict) or not isinstance(tracked := error.get(resume_waits.UNOBSERVED_SESSIONS_KEY), list):
        return result
    # Codexの子threadは担当のDBにないため、欄に残す。 pyfltr: allow-comment(外部制約)
    threads = [identifier for identifier in tracked if not agents_db.is_agent_id(identifier)]
    kept = {**error, resume_waits.UNOBSERVED_SESSIONS_KEY: threads}
    if not threads:
        del kept[resume_waits.UNOBSERVED_SESSIONS_KEY]
    if kept:
        return {**result, "error": kept}
    return {key: value for key, value in result.items() if key != "error"}
