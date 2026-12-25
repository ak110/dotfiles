import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._testing.atk_support import _mark_fetched
from agent_toolkit._testing.git_repository import leaf_git_commands as leaf_git_commands
from agent_toolkit._testing.wi_listing_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import _GitCall, _make_subprocess_fake, _setup_notes, _write_awi_file

_READ_ARGV = pytest.mark.parametrize(
    "argv", [["list"], ["show", "fb-001.md"], ["grep", "searchword"]], ids=["list", "show", "grep"]
)


def _run_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    argv: list[str],
    *,
    fetched_seconds_ago: float,
) -> list[_GitCall]:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "fb-001.md", body="searchword")
    _mark_fetched(notes, seconds_ago=fetched_seconds_ago)
    git_calls: list[_GitCall] = []
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", *argv], home=tmp_path)
    assert exc_info.value.code == 0
    return git_calls


@pytest.mark.usefixtures("leaf_git_commands")
class TestReadSkipPull:
    @_READ_ARGV
    def test_skip_pull_omits_git_pull(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
    ) -> None:
        git_calls = _run_read(monkeypatch, tmp_path, [*argv, "--skip-pull"], fetched_seconds_ago=60)

        assert not any(c["cmd"][:2] in (["git", "fetch"], ["git", "merge"], ["git", "rebase"]) for c in git_calls)
        assert not capsys.readouterr().err

    @_READ_ARGV
    @pytest.mark.parametrize("agent_environment", [False, True])
    def test_recent_sync_is_reused_without_remote_pull(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
        agent_environment: bool,
    ) -> None:
        if agent_environment:
            monkeypatch.setenv("AI_AGENT", "1")

        git_calls = _run_read(monkeypatch, tmp_path, argv, fetched_seconds_ago=0)

        assert not any(call["cmd"][:2] in (["git", "fetch"], ["git", "merge"]) for call in git_calls)
        assert not capsys.readouterr().err

    @_READ_ARGV
    def test_pull_forces_remote_sync_after_recent_sync(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        argv: list[str],
    ) -> None:
        git_calls = _run_read(monkeypatch, tmp_path, [*argv, "--pull"], fetched_seconds_ago=0)

        git_commands = [call["cmd"][:2] for call in git_calls]
        assert ["git", "fetch"] in git_commands
        assert ["git", "merge"] in git_commands

    @_READ_ARGV
    def test_skip_pull_and_pull_are_mutually_exclusive(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", *argv, "--skip-pull", "--pull"], home=tmp_path)

        assert exc_info.value.code == 2
        assert "not allowed with argument" in capsys.readouterr().err
