"""公開済みで反映後の観測だけが残る先行を持つ後続の着手可否を、ローカルGitで確かめる。  pyfltr: allow-comment"""

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import config
from agent_toolkit._atk.wi import listing, partial_record, readiness
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing import wi_entry_files

_REPO = "example.test/team/one"
_OTHER = "example.test/team/other"
_PRIOR = "20261201-000000-001.md"
_FOLLOWER = "20261201-000000-002.md"


@pytest.fixture(name="commits")
def _commits(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """公開済みのcommitと、手元だけにあるcommitを返す。`next`の系統には、どちらも含まれない。  pyfltr: allow-comment"""
    path = git.init_repository(
        tmp_path / "one", initial_branch="main", origin=f"https://{_REPO}.git", files={"a": "0"}, commit_message="base"
    )
    git.run_git(path, "update-ref", "refs/remotes/origin/next", "HEAD")
    (path / "a").write_text("1", encoding="utf-8")
    git.commit_all(path, "published")
    git.run_git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    git.run_git(path, "config", "branch.main.remote", "origin")
    git.run_git(path, "config", "branch.main.merge", "refs/heads/main")
    (path / "a").write_text("2", encoding="utf-8")
    git.commit_all(path, "local")
    _register(monkeypatch, path)
    return git.git_output(path, "rev-parse", "HEAD~1"), git.git_output(path, "rev-parse", "HEAD")


def _register(monkeypatch: pytest.MonkeyPatch, path: pathlib.Path, **branches: Any) -> None:
    entry = {"edit": "allow", "path": str(path), "process_loop": True, **branches}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({_REPO: entry}))


def _queue(notes: pathlib.Path, commit: str, *, prior_repo: str = _REPO, extra: str = "") -> pathlib.Path:
    wi_entry_files.write_awi(notes, _PRIOR, state="processing", target_repo=prior_repo)
    wi_entry_files.append_observation_resume(notes, _PRIOR, commit)
    follower = wi_entry_files.write_awi(notes, _FOLLOWER, depends_on=(_PRIOR,), target_repo=_REPO)
    follower.write_text(follower.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\n{extra}"), encoding="utf-8")
    return wi_entry_files.entry_path(notes, _PRIOR)


def _startable(notes: pathlib.Path) -> bool:
    """全体の判定と、候補の表が使う対象ごとの判定が同じ結果になることも確かめる。  pyfltr: allow-comment"""
    whole = _FOLLOWER in readiness.calculate_readiness(notes, None).ready
    scopes = listing.configured_repo_snapshot(notes, config.resolve_configured_repositories())
    assert whole == any(_FOLLOWER in scope.readiness.ready for scope in scopes)
    return whole


def test_follower_starts_after_the_precedent_is_published(tmp_path: pathlib.Path, commits: tuple[str, str]) -> None:
    _queue(tmp_path / "notes", commits[0])
    assert _startable(tmp_path / "notes")


def test_follower_waits_for_an_unpublished_precedent(tmp_path: pathlib.Path, commits: tuple[str, str]) -> None:
    notes = tmp_path / "notes"
    _queue(notes, commits[1])
    assert not _startable(notes)
    # 公開された後は、同じプロセスのままで着手できるようになる。  pyfltr: allow-comment
    git.run_git(tmp_path / "one", "update-ref", "refs/remotes/origin/main", commits[1])
    assert _startable(notes)


def test_follower_that_needs_the_observation_waits_after_its_recheck_passed(
    tmp_path: pathlib.Path, commits: tuple[str, str]
) -> None:
    notes = tmp_path / "notes"
    _queue(notes, commits[0], extra="cooldown_until: '2026-01-01T00:00:00+00:00'\ncooldown_recheck: '1'\n")
    assert not _startable(notes)


def test_follower_waits_while_the_precedent_is_still_being_implemented(
    tmp_path: pathlib.Path, commits: tuple[str, str]
) -> None:
    notes = tmp_path / "notes"
    prior = _queue(notes, commits[0])
    prior.write_text(prior.read_text(encoding="utf-8") + "\n" + partial_record.body(commits[0]), encoding="utf-8")
    assert not _startable(notes)


def test_follower_waits_for_a_precedent_in_another_repository(tmp_path: pathlib.Path, commits: tuple[str, str]) -> None:
    _queue(tmp_path / "notes", commits[0], prior_repo=_OTHER)
    assert not _startable(tmp_path / "notes")


@pytest.mark.parametrize(("branch", "expected"), [("main", True), ("next", False)])
def test_follower_checks_its_own_target_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, commits: tuple[str, str], branch: str, expected: bool
) -> None:
    _register(monkeypatch, tmp_path / "one", branches=["main", "next"], default_branch="main")
    _queue(tmp_path / "notes", commits[0], extra=f"target_branch: {branch}\n")
    assert _startable(tmp_path / "notes") is expected
