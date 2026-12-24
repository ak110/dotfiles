"""`transcript_path`はサブエージェント内で発火した`PreToolUse`・`PostToolUse`でもセッション本体の記録を指すため、呼出主
体を判別できない（2026年9月2日、Claude Code公式ドキュメント<https://code.claude.com/docs/en/hooks.md>の
`Common input fields`節で、`agent_id`が
「Present only when the hook fires inside a subagent call. Use this to distinguish subagent hook calls from main-thread calls.」
と定義されていることを確認した。再検証は同節を読む）。 pyfltr: allow-comment(外部制約)
"""

from __future__ import annotations

import os
lazy from collections.abc import Mapping

lazy from agent_toolkit._common.delegated_session import is_delegated

MAIN_AGENT_ID = "main"


def resolve_hook_agent_id(payload: object) -> str:
    if isinstance(payload, dict):
        agent_id = payload.get("agent_id")
        if isinstance(agent_id, str) and agent_id:
            return agent_id
    return MAIN_AGENT_ID


def is_main_agent_context(payload: object, environ: Mapping[str, str] | None = None) -> bool:
    return resolve_hook_agent_id(payload) == MAIN_AGENT_ID and not is_delegated(os.environ if environ is None else environ)
