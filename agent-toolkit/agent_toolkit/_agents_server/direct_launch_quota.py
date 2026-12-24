from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping

from agent_toolkit._agents_server import backends, launch_admission
from agent_toolkit._common import delegated_session

_CLAUDE_NEXT_ACTION = "枠のリセット後に同じ入口で起動し直す。agents_serverが新規起動を止めている間は、直接起動で枠を使わない。"


def blocked_reason(
    engine: str, model_type: str = "delegate", *, env: Mapping[str, str] | None = None, finishing: bool = False
) -> str | None:
    if engine not in {"claude", "codex"}:
        raise ValueError(f"未対応のengine: {engine}")
    environment = os.environ if env is None else env
    caller = next((value for name in delegated_session.CURRENT_CONVERSATION_ENVS if (value := environment.get(name))), None)
    try:
        asyncio.run(
            launch_admission.check(
                (engine, "", ""),
                model_type,
                new_work=launch_admission.new_work(caller, finishing=finishing, env=environment),
                entry="direct",
                env=environment,
            )
        )
    except backends.StartCandidateUnavailable as error:
        next_action = _CLAUDE_NEXT_ACTION if engine == "claude" else error.next_action or _CLAUDE_NEXT_ACTION
        return f"{error.reason}\n次の操作: {next_action}"
    return None
