import pathlib
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi.layout import entry_state_of
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.wi_mutations_transitions_support import _BulkTtyInput


@pytest.mark.parametrize(("action", "state"), [("reject", "rejected"), ("adopt", "adopted")])
def test_bulk_skip_push_does_not_send_legacy_migration(tmp_path: pathlib.Path, action: str, state: str) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(tmp_path / "private-notes", initial_branch="main", origin=str(remote))
    candidate = "20261202-000000-001.md"
    reservation = "20261202-000000-002.md"
    companion = "20261202-000000-003.md"
    wi_entry_files.write_awi(notes, candidate)
    wi_entry_files.write_awi(notes, reservation, state="processing", target_repo="github.com/example/other")
    wi_entry_files.write_awi(notes, companion, target_repo="internal/agent-toolkit/reservations")
    for name, metadata in (
        (reservation, f"reservation: {{companion: {companion}}}\n"),
        (
            companion,
            f"reservation_companion: {{target_repo: github.com/example/other, "
            f"target_filename: {reservation}, token_hash: {'a' * 64}}}\n",
        ),
    ):
        path = wi_entry_files.entry_path(notes, name)
        path.write_text(path.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\n{metadata}"), encoding="utf-8")
    git_repository.commit_all(notes, "initial candidates")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    remote_before = git_repository.run_git(remote, "rev-parse", "refs/heads/main").stdout

    with pytest.raises(SystemExit) as exc:
        atk.main(
            ["wi", action, "--all", "--yes", "--skip-push", "--skip-pull", "--target-repo=github.com/example/repo"],
            home=tmp_path,
        )

    assert exc.value.code == 0
    assert entry_state_of(wi_entry_files.entry_path(notes, candidate)) == state
    assert git_repository.run_git(notes, "rev-parse", "HEAD").stdout != remote_before
    assert git_repository.run_git(remote, "rev-parse", "refs/heads/main").stdout == remote_before


def test_bulk_hold_applies_only_to_unchanged_confirmed_entries(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(tmp_path / "private-notes", initial_branch="main", origin=str(remote))
    changed, kept = "20261202-000000-001.md", "20261202-000000-002.md"
    added = "20261202-000000-003.md"
    for name in (changed, kept):
        wi_entry_files.write_awi(notes, name)
    git_repository.commit_all(notes, "initial candidates")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--branch", "main", str(remote), str(peer))

    def confirm(_prompt: str) -> str:
        changed_path = wi_entry_files.entry_path(peer, changed)
        changed_path.write_text(changed_path.read_text(encoding="utf-8") + "別cloneで編集\n", encoding="utf-8")
        wi_entry_files.write_awi(peer, added)
        git_repository.commit_all(peer, "update candidates during confirmation")
        git_repository.run_git(peer, "push")
        return "y"

    monkeypatch.setattr(sys, "stdin", _BulkTtyInput(""))
    monkeypatch.setattr("builtins.input", confirm)
    with pytest.raises(SystemExit) as exc:
        atk.main(["wi", "hold", "--all", "--target-repo=github.com/example/repo"], home=tmp_path)

    assert exc.value.code == 0
    assert "確認後に変更されたため保留しない: " + changed in capsys.readouterr().out
    with pytest.raises(SystemExit) as sync_exit:
        atk.main(["wi", "commit"], home=tmp_path)
    assert sync_exit.value.code == 0
    git_repository.run_git(peer, "pull", "--ff-only")
    assert entry_state_of(wi_entry_files.entry_path(peer, kept)) == "hold"
    assert entry_state_of(wi_entry_files.entry_path(peer, changed)) == "inbox"
    assert "別cloneで編集" in wi_entry_files.entry_path(peer, changed).read_text(encoding="utf-8")
    assert entry_state_of(wi_entry_files.entry_path(peer, added)) == "inbox"
