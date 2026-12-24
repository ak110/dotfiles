import pathlib
import shutil

import pytest

from agent_toolkit import atk
from agent_toolkit._common import network_retry
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import REAL_GIT_CPU, interfere_with_fetch


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), files={"README.md": "notes\n"}, commit_message="base"
    )
    git_repository.run_git(notes, "push", "--quiet", "--set-upstream", "origin", "main")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return notes


def _candidates(home: pathlib.Path) -> object:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "process-loop", "candidates", "--pull"], home=home, _output_capture_active=True)
    return result.value.code


@REAL_GIT_CPU
def test_candidates_pull_survives_another_operation_advancing_the_tracking_ref(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, notes: pathlib.Path
) -> None:
    retry = network_retry.retry_call
    monkeypatch.setattr(network_retry, "retry_call", lambda op, **kwargs: retry(op, initial_delay=0.001, **kwargs))
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(tmp_path / "remote.git"), str(peer))
    git_repository.run_git(peer, "config", "user.name", "peer")
    git_repository.run_git(peer, "config", "user.email", "peer@example.invalid")
    (peer / "peer.md").write_text("peer\n", encoding="utf-8")
    advanced = git_repository.commit_all(peer, "peer")
    git_repository.run_git(peer, "push", "--quiet", "origin", "main")
    log = interfere_with_fetch(notes, advanced, "advance")

    assert _candidates(tmp_path) == 0

    assert log.read_text(encoding="utf-8").split() == ["fetch", "fetch"]
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == advanced


@REAL_GIT_CPU
def test_candidates_pull_reports_git_failure_without_traceback(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.rmtree(tmp_path / "remote.git")

    assert _candidates(tmp_path) == 1

    error = capsys.readouterr().err
    assert f"private-notesのpullに失敗した: {notes}" in error
    assert "Git操作に失敗した" not in error
