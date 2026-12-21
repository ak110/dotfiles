"""レーン担当の会話が、どのスーパーバイザーのどのレーンとして起動されたかを確かめる。pyfltr: allow-comment"""

from __future__ import annotations

from typing import Any

from agent_toolkit._common import task_documents
from agent_toolkit._common.session_registry_records import recorded_owner_root
from agent_toolkit._common.session_registry_state import released_source


def worker_identity(payload: dict[str, Any]) -> tuple[str | None, str] | None:
    """レーン担当が起動された時点のスーパーバイザーとレーンを返す。 pyfltr: allow-comment"""
    info = released_source(payload)
    if not isinstance(info, dict) or info.get("task_role") != "exec.subagent.md" or not isinstance(info.get("prompt"), str):
        return None
    try:
        lane = task_documents.task_prompt_inputs(info["prompt"]).get("レーン識別子")
    except ValueError:
        return None
    return (recorded_owner_root(payload) or recorded_owner_root(info), lane) if lane else None
