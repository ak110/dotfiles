import os
import pathlib

import pytest

from agent_toolkit._atk import publisher
from agent_toolkit._atk.wi import archive_writer, background_sync
from agent_toolkit._git import command, environment
from agent_toolkit._testing import git_repository


def _published(root: pathlib.Path, name: str) -> tuple[pathlib.Path, pathlib.Path]:
    remote = git_repository.init_bare_repository(root / f"{name}.git")
    repo = git_repository.init_repository(
        root / name, initial_branch="main", origin=str(remote), files={f"{name}.md": name}, commit_message=name
    )
    git_repository.run_git(repo, "push", "-u", "origin", "main")
    return repo, remote


def _state(*repositories: pathlib.Path) -> list[str]:
    return [
        git_repository.git_output(repo, *args) for repo in repositories for args in (("show-ref",), ("count-objects", "-v"))
    ]


@pytest.fixture(name="notes_from_public")
def _notes_from_public(tmp_path, monkeypatch):
    """公開リポジトリの未公開commitを持つlinked worktreeで、commit hookが動いた時の環境にする。  pyfltr: allow-comment"""
    notes, notes_remote = _published(tmp_path, "notes")
    public, public_remote = _published(tmp_path, "public")
    worktree = tmp_path / "worktree"
    git_repository.run_git(public, "worktree", "add", "-b", "topic", "--track", str(worktree), "origin/main")
    (worktree / "unpublished.md").write_text("未公開", encoding="utf-8")
    git_repository.commit_all(worktree, "未公開")
    (notes / "private.md").write_text("非公開", encoding="utf-8")
    git_repository.commit_all(notes, "非公開")
    before = _state(public, public_remote)
    git_dir = git_repository.git_output(worktree, "rev-parse", "--absolute-git-dir")
    with monkeypatch.context() as scoped:
        scoped.setenv("GIT_DIR", git_dir)
        scoped.setenv("GIT_INDEX_FILE", f"{git_dir}/index")
        scoped.setenv("GIT_PREFIX", "")
        scoped.setenv("GIT_COMMON_DIR", str(public / ".git"))
        scoped.setenv("GIT_WORK_TREE", str(worktree))
        scoped.setenv("GIT_OBJECT_DIRECTORY", str(public / ".git" / "objects"))
        scoped.setenv("GIT_CONFIG_PARAMETERS", f"'color.ui'='never' 'remote.origin.pushurl'='{public_remote.as_posix()}'")
        yield notes, notes_remote, public
    assert _state(public, public_remote) == before


def test_worker_sends_private_notes_only_to_their_remote(notes_from_public) -> None:
    notes, notes_remote, _public = notes_from_public

    background_sync.run(notes)

    assert background_sync.read_status(notes)["state"] == "synced"
    head = command.output(["rev-parse", "HEAD"], notes)
    assert command.output(["log", "-1", "--format=%s"], notes) == "非公開"
    assert command.output(["rev-parse", "main"], notes_remote) == head


def test_worker_receives_into_private_notes(notes_from_public, tmp_path) -> None:
    notes, notes_remote, _public = notes_from_public
    peer = tmp_path / "peer"
    command.run(["clone", "-q", str(notes_remote), str(peer)], tmp_path, check=True)
    (peer / "peer.md").write_text("別ホスト", encoding="utf-8")
    command.run(["add", "peer.md"], peer, check=True)
    command.run(["commit", "-qm", "別ホスト"], peer, check=True)
    command.run(["push", "-q"], peer, check=True)

    background_sync.run(notes)

    assert (notes / "peer.md").read_text(encoding="utf-8") == "別ホスト"
    assert command.output(["log", "--format=%s", "main"], notes_remote).splitlines() == ["非公開", "別ホスト", "notes"]


def test_commits_built_on_a_separate_index_stay_in_private_notes(notes_from_public) -> None:
    notes, _notes_remote, public = notes_from_public
    head = command.output(["rev-parse", "HEAD"], notes)
    owner = publisher.Publisher(**dict.fromkeys(publisher.Publisher.__dataclass_fields__, "値"))

    archived = archive_writer._commit(notes, head, "ledger.gz", b"ledger", {})
    candidate = publisher._candidate(notes, "publisher.json", head, owner)

    for commit, added in ((archived, "ledger.gz"), (candidate, "publisher.json")):
        assert command.output(["ls-tree", "--name-only", commit], notes).splitlines() == sorted(
            ["notes.md", "private.md", added]
        )
        assert command.run(["cat-file", "-e", commit], public, capture_output=True).returncode != 0


def test_only_calls_that_name_a_repository_leave_the_callers_one(notes_from_public) -> None:
    notes, _notes_remote, _public = notes_from_public
    subject = ["log", "-1", "--format=%s"]

    def read(args: list[str], cwd: pathlib.Path | None = None, env: dict[str, str] | None = None) -> str:
        return command.run(args, cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()

    assert read(subject, notes) == "非公開"
    assert read(["-C", str(notes), *subject]) == "非公開"
    assert read([f"--git-dir={notes / '.git'}", *subject]) == "非公開"
    assert read(["--git-dir", str(notes / ".git"), *subject]) == "非公開"
    # hookの検査は、cwdを省くか環境を明示して、今のcommitが使うリポジトリとindexを読む。  # pyfltr: allow-comment
    assert read(subject) == "未公開"
    assert read(subject, notes, dict(os.environ)) == "未公開"


def test_selected_index_is_used_only_in_its_scope(notes_from_public, tmp_path) -> None:
    notes, _notes_remote, _public = notes_from_public
    with environment.index_scope(tmp_path / "index"):
        command.run(["read-tree", "--empty"], notes, check=True)
        assert command.output(["ls-files"], notes) == ""
        with environment.index_scope(None):
            assert command.output(["ls-files"], notes) == ""
    assert command.output(["ls-files"], notes).splitlines() == ["notes.md", "private.md"]
