import logging
import os
import pathlib
import shutil
import sys

import pytest
from agent_toolkit._testing.git_repository import init_repository, run_git
from agent_toolkit._testing.prek_tool import require_project_prek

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


def test_installs_missing_hooks_despite_session_hooks_path(
    repo: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prek = require_project_prek()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shutil.copy2(prek, bin_dir / prek.name)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)

    outcome = setup_commit_hook.run(repo)

    assert outcome.changed and not outcome.notices
    assert "prek" in (repo / ".git/hooks/pre-commit").read_text(encoding="utf-8")
    assert (repo / ".git/hooks/pre-push").read_text(encoding="utf-8") == setup_commit_hook.PRE_PUSH
    assert os.access(repo / ".git/hooks/pre-push", os.X_OK) or os.name == "nt"


def test_keeps_existing_hooks(repo: pathlib.Path) -> None:
    hooks = repo / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("pre-commit", "pre-push"):
        (hooks / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    outcome = setup_commit_hook.run(repo)

    assert not outcome.changed and not outcome.notices
    assert {path.name: path.read_text(encoding="utf-8") for path in hooks.iterdir() if not path.name.endswith(".sample")} == {
        "pre-commit": "#!/bin/sh\nexit 0\n",
        "pre-push": "#!/bin/sh\nexit 0\n",
    }


def test_skips_quietly_without_prek(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(setup_commit_hook, "_prek", lambda _root: None)

    with caplog.at_level(logging.DEBUG, logger=setup_commit_hook.__name__):
        outcome = setup_commit_hook.run(repo)

    assert not outcome.changed and not outcome.notices
    assert not (repo / ".git/hooks/pre-commit").exists()
    assert not (repo / ".git/hooks/pre-push").exists()
    assert [record.levelno for record in caplog.records] == [logging.DEBUG]


def test_reports_install_commands_when_hooks_cannot_be_installed(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_commit_hook, "_prek", lambda _root: sys.executable)
    monkeypatch.setattr(pathlib.Path, "open", _deny_open)

    outcome = setup_commit_hook.run(repo)

    assert not outcome.changed
    assert [notice.command for notice in outcome.notices] == [
        "prek install -c .pre-commit-config.yaml",
        "make install-plugin-version-hook",
    ]
    assert not (repo / ".git/hooks/pre-commit").exists()
    assert not (repo / ".git/hooks/pre-push").exists()


def _deny_open(path: pathlib.Path, *args: object, **kwargs: object) -> object:
    del args, kwargs
    raise PermissionError(f"denied: {path}")


@pytest.mark.parametrize("scope", ["global", "local"])
def test_leaves_user_hooks_path_outside_git_directory(
    repo: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    shared = tmp_path / "shared-hooks"
    shared.mkdir()
    if scope == "global":
        config = tmp_path / "gitconfig"
        config.write_text(f"[core]\n\thooksPath = {shared.as_posix()}\n", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    else:
        run_git(repo, "config", "core.hooksPath", shared.as_posix())

    outcome = setup_commit_hook.run(repo)

    assert not outcome.changed and not outcome.notices
    assert not list(shared.iterdir())
    other = init_repository(tmp_path / "other", files={"a.txt": "a\n"}, commit_message="基点")
    if scope == "local":
        run_git(other, "config", "core.hooksPath", shared.as_posix())
    (other / "a.txt").write_text("b\n", encoding="utf-8")
    run_git(other, "commit", "-am", "他のリポジトリ")


def test_registered_public_repository_uses_dotfiles_checker(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checker = repo / "scripts/check_push_terms.py"
    checker.parent.mkdir()
    checker.touch()
    other = init_repository(repo.parent / "other", files={"a": "a"}, commit_message="base")
    run_git(other, "remote", "add", "origin", "https://github.com/ak110/gv.git")
    settings = {"github.com/ak110/gv": {"path": str(other)}, "github.com/ak110/lc": {}}
    monkeypatch.setattr(setup_commit_hook.config_settings, "repository_settings", lambda **_kwargs: settings)
    monkeypatch.setattr(setup_commit_hook, "_prek", lambda _root: sys.executable)
    (repo / ".git/hooks").mkdir(exist_ok=True)
    (repo / ".git/hooks/pre-commit").touch()
    hook = other / ".git/hooks/pre-push"
    assert setup_commit_hook.run(repo).changed
    assert checker.as_posix() in hook.read_text(encoding="utf-8")
    assert hook.read_text(encoding="utf-8").endswith(' "$2"\n')
    assert not setup_commit_hook.run(repo).changed
    hook.write_text("custom", encoding="utf-8")
    assert setup_commit_hook.run(repo).notices
    assert hook.read_text(encoding="utf-8") == "custom"
    if sys.platform != "win32":
        hook.unlink()
        hook.symlink_to("pre-commit")
        assert setup_commit_hook.run(repo).notices
        assert hook.is_symlink() and not (hook.parent / "pre-commit").exists()
