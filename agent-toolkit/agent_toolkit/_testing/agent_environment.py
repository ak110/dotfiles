import pytest

from agent_toolkit._atk.environment import AGENT_ENVIRONMENT_VARIABLES


def clear_agent_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in AGENT_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
