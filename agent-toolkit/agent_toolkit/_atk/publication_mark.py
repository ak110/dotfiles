from __future__ import annotations

import os
import pathlib
import time

from agent_toolkit._common import agents_db, session_state
from agent_toolkit._git import worktrees

_KEY = "publishing"
_VALID_SECONDS = 3 * 60 * 60
"""公開の途中で止まった担当がほかの仕事を続けても、次の公開をいつまでも待たせない。
2026年12月23日から26日の定時の14便は、どれも締切から90分以内にマージまで進んだ。
pyfltr: allow-comment(判断の理由)
"""


def begin(tree: pathlib.Path) -> None:
    if os.environ.get(agents_db.AGENT_ENV):
        _update({"repo": str(worktrees.list_worktrees(tree)[0].path), "at": time.time()})


def end() -> None:
    _update(None)


def _update(mark: dict[str, object] | None) -> None:
    if agent := os.environ.get(agents_db.AGENT_ENV):
        session_state.update_state(agent, lambda state: {**state, _KEY: mark})


def repository(agent: str) -> pathlib.Path | None:
    mark = session_state.read_state(agent).get(_KEY)
    if not mark or time.time() - mark["at"] > _VALID_SECONDS:
        return None
    return pathlib.Path(mark["repo"]).resolve()
