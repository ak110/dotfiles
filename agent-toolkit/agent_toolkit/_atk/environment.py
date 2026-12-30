import os
import sys
from collections.abc import Mapping
from typing import TextIO

AGENT_ENVIRONMENT_VARIABLES = ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT")


def is_antigravity_shell() -> bool:
    return bool(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))


def is_agent_environment(environment: Mapping[str, str] | None = None) -> bool:
    values = os.environ if environment is None else environment
    return any(name in values for name in AGENT_ENVIRONMENT_VARIABLES)


def is_human_terminal(stream: TextIO | None = None) -> bool:
    if is_agent_environment():
        return False
    target = sys.stderr if stream is None else stream
    try:
        return target.isatty()
    except AttributeError, ValueError:
        return False
