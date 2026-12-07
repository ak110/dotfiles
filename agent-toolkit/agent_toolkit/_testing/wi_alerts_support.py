import pytest

from agent_toolkit._atk.wi import alerts


@pytest.fixture(name="_fixed_branch_heads", autouse=True)
def fixed_branch_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alerts, "_github_head", lambda _repo, _branch: "current-head")
    monkeypatch.setattr(alerts, "_gitlab_head", lambda _repo, _branch: "current-head")
