from __future__ import annotations

import pathlib
from collections.abc import Mapping
from typing import Any

from agent_toolkit._git.worktree_exclude import WORKTREE_PARENT


def name(row: Mapping[str, Any]) -> str:
    """レーンの表示名はリポジトリの間で重なるため、リポジトリ名を添える。 pyfltr: allow-comment(判断の理由)"""
    label = str(row.get("label") or "名前なし")
    if not (cwd := row.get("cwd")):
        return label
    place = pathlib.PurePath(str(cwd))
    marker = WORKTREE_PARENT.parts
    for index in range(1, len(place.parts)):
        if place.parts[index : index + len(marker)] == marker:
            return f"{place.parts[index - 1]} {label}"
    return f"{place.name} {label}"
