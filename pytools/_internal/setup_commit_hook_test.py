import pathlib

import pytest
from agent_toolkit._testing.git_repository import init_repository

from pytools._internal import setup_commit_hook

_CONFIG = (
    "repos:\n  - repo: local\n    hooks:\n"
    "      - id: noop\n        name: noop\n        entry: 'true'\n        language: system\n"
)


@pytest.fixture(name="repo")
def _repo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    repo = init_repository(tmp_path / "dotfiles", files={".pre-commit-config.yaml": _CONFIG}, commit_message="基点")
    sessions = tmp_path / "session-hooks"
    sessions.mkdir()
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.hooksPath'='{sessions.as_posix()}'")
    return repo


def test_installs_missing_hook_despite_session_hooks_path(repo: pathlib.Path) -> None:
    outcome = setup_commit_hook.run(repo)

    assert outcome.changed and not outcome.notices
    assert "prek" in (repo / ".git/hooks/pre-commit").read_text(encoding="utf-8")


def test_keeps_existing_hook(repo: pathlib.Path) -> None:
    hook = repo / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    outcome = setup_commit_hook.run(repo)

    assert not outcome.changed and not outcome.notices
    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\nexit 0\n"


def test_reports_install_command_without_prek(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_commit_hook, "_prek", lambda _root: None)

    outcome = setup_commit_hook.run(repo)

    assert not outcome.changed
    assert [notice.command for notice in outcome.notices] == ["prek install -c .pre-commit-config.yaml"]
    assert not (repo / ".git/hooks/pre-commit").exists()
