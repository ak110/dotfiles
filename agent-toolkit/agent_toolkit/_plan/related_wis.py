from __future__ import annotations

import pathlib

from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._plan import structure as _plan_structure


def plan_related_wis(content: str, path: pathlib.Path) -> set[str]:
    metadata, errors = _plan_structure.parse_plan_metadata(content)
    if metadata is None or errors:
        raise ActionableError(
            f"計画の関連WIを確定できません: {path}",
            next_action="`atk run-script wi-processing-list-check -- <一覧の絶対パス>`で構造を確かめ、直してから再実行する",
        )
    return {wi for wi, _summary in metadata.related_wi}
