"""公開後の確認が、元の実装の公開を待つことを、実際のGitのリポジトリで確かめる。  pyfltr: allow-comment"""

import datetime
import json
import pathlib
import time

import pytest

from agent_toolkit._atk.loop import selection, snapshot
from agent_toolkit._atk.wi import listing, readiness, release_wait
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing import wi_entry_files

_REPO = "example.test/team/one"
_ORIGINAL = "20261201-000000-001.md"
_CHECK = "20261201-000000-002.md"


@pytest.fixture(name="repo")
def _repo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    path = git.init_repository(
        tmp_path / "one", initial_branch="develop", origin=f"https://{_REPO}.git", files={"a": "0"}, commit_message="base"
    )
    for branch in ("develop", "master"):
        git.run_git(path, "update-ref", f"refs/remotes/origin/{branch}", "HEAD")
    for number in (1, 2):
        (path / "a").write_text(str(number), encoding="utf-8")
        git.commit_all(path, f"implementation {number}")
    _register(monkeypatch, path)
    # 60秒の間は確かめ直さないので、次の判定までに61秒たったことにする。  pyfltr: allow-comment
    clock = iter(range(0, 10**9, 61))
    monkeypatch.setattr(time, "monotonic", lambda: float(next(clock)))
    return path


def _register(monkeypatch: pytest.MonkeyPatch, path: pathlib.Path) -> None:
    entry = {"edit": "allow", "path": str(path), "process_loop": True, "branches": ["develop", "master"]}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({_REPO: entry | {"default_branch": "develop"}}))


def _publish(repo: pathlib.Path, branch: str, commit: str = "HEAD") -> None:
    git.run_git(repo, "update-ref", f"refs/remotes/origin/{branch}", commit)


def _queue(tmp_path: pathlib.Path, commits: list[str], *, state: str = "adopted", extra: str = "") -> pathlib.Path:
    notes = tmp_path / "notes"
    original = wi_entry_files.write_awi(notes, _ORIGINAL, state=state, target_repo=_REPO)
    result = "".join(f"- 対応commit: {commit}\n" for commit in commits)
    original.write_text(f"{original.read_text(encoding='utf-8')}\n## 処理結果\n\n- 採否: {state}\n{result}", encoding="utf-8")
    check = wi_entry_files.write_awi(notes, _CHECK, depends_on=(_ORIGINAL,), target_repo=_REPO)
    text = check.read_text(encoding="utf-8")
    check.write_text(text.replace("type: awi\n", f"type: awi\nobserves: {_ORIGINAL}\n{extra}"), encoding="utf-8")
    return notes


def _reason(notes: pathlib.Path) -> str | None:
    """着手できるならNoneを返す。  pyfltr: allow-comment

    全体の判定、索引からの判定、候補の表が使う対象ごとの判定が一致することも確かめる。
    """
    result = readiness.calculate_readiness(notes, None)
    entries = snapshot.scan_entries(notes)
    assert entries is not None
    indexed = readiness.calculate_readiness(notes, None, snapshot=readiness.snapshot_from_index(entries))
    assert (indexed.ready, indexed.blocked_reasons) == (result.ready, result.blocked_reasons)
    scopes = listing.configured_repo_snapshot(notes)
    assert (_CHECK in result.ready) == any(_CHECK in scope.readiness.ready for scope in scopes)
    assert (_CHECK in result.ready) == (_CHECK not in result.blocked_reasons)
    return result.blocked_reasons.get(_CHECK)


def _table(notes: pathlib.Path) -> str:
    return selection.table(notes, None, listing.configured_repo_snapshot(notes), (), datetime.datetime.now(datetime.UTC))


def test_check_waits_until_every_commit_is_published(tmp_path: pathlib.Path, repo: pathlib.Path) -> None:
    notes = _queue(tmp_path, [git.git_output(repo, "rev-parse", "--short", name) for name in ("HEAD~1", "HEAD")])
    assert _reason(notes) == readiness.RELEASE_WAIT
    assert f"元の実装の公開待ち: 1件（{_CHECK}）" in _table(notes)
    _publish(repo, "develop", "HEAD~1")
    assert _reason(notes) == readiness.RELEASE_WAIT
    _publish(repo, "develop")
    assert _reason(notes) is None
    assert "元の実装の公開待ち" not in _table(notes)


def test_check_for_the_release_waits_for_that_branch(tmp_path: pathlib.Path, repo: pathlib.Path) -> None:
    notes = _queue(tmp_path, [git.git_output(repo, "rev-parse", "HEAD")], extra="observes_branch: master\n")
    _publish(repo, "develop")
    assert _reason(notes) == readiness.RELEASE_WAIT
    _publish(repo, "master")
    assert _reason(notes) is None


def test_due_date_still_holds_a_published_check(tmp_path: pathlib.Path, repo: pathlib.Path) -> None:
    _publish(repo, "develop")
    due = "cooldown_until: '2999-01-01T00:00:00+09:00'\n"
    notes = _queue(tmp_path, [git.git_output(repo, "rev-parse", "HEAD")], extra=due)
    assert _reason(notes) == "cooldown-until"


def test_commit_made_elsewhere_and_not_fetched_is_not_published(tmp_path: pathlib.Path, repo: pathlib.Path) -> None:
    assert repo.is_dir()
    assert _reason(_queue(tmp_path, ["0123456789"])) == readiness.RELEASE_WAIT


@pytest.mark.parametrize(("days", "expected"), [(6, readiness.RELEASE_WAIT), (8, None)])
def test_check_is_not_held_forever_by_a_commit_that_never_appears(
    tmp_path: pathlib.Path, repo: pathlib.Path, days: int, expected: str | None
) -> None:
    assert repo.is_dir()
    due = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days)
    assert _reason(_queue(tmp_path, ["0123456789"], extra=f"cooldown_until: '{due.isoformat()}'\n")) == expected


@pytest.mark.parametrize("missing", ["repository", "branch", "commit", "adoption"])
def test_check_is_not_held_when_the_release_cannot_be_told(
    tmp_path: pathlib.Path, repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    commits = [] if missing == "commit" else [git.git_output(repo, "rev-parse", "HEAD")]
    notes = _queue(tmp_path, commits, state="rejected" if missing == "adoption" else "adopted")
    if missing == "repository":
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "{}")
        assert _CHECK in readiness.calculate_readiness(notes, None).ready
        return
    if missing == "branch":
        git.run_git(repo, "update-ref", "-d", "refs/remotes/origin/develop")
    assert _reason(notes) is None


@pytest.mark.parametrize("published", [False, True])
def test_repeated_listing_does_not_run_git(
    tmp_path: pathlib.Path, repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, published: bool
) -> None:
    if published:
        _publish(repo, "develop")
    notes = _queue(tmp_path, [git.git_output(repo, "rev-parse", "HEAD")])
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)
    before = readiness.calculate_readiness(notes, None)
    monkeypatch.setattr(release_wait.git_command, "run", lambda *_args, **_kwargs: pytest.fail("gitを起動した"))
    assert readiness.calculate_readiness(notes, None) == before


def test_missing_commit_is_not_fetched_from_a_partial_clone(tmp_path: pathlib.Path, repo: pathlib.Path) -> None:
    """部分クローンの手元にないcommitを、一覧のたびに取りに行かない。  pyfltr: allow-comment"""
    provider = git.init_repository(tmp_path / "provider", initial_branch="main", commit_message="リモートだけの実装")
    git.run_git(provider, "config", "uploadpack.allowFilter", "true")
    git.run_git(repo, "remote", "add", "cache", provider.as_uri())
    git.run_git(repo, "config", "remote.cache.promisor", "true")
    git.run_git(repo, "config", "remote.cache.partialclonefilter", "blob:none")
    missing = git.git_output(provider, "rev-parse", "HEAD")
    assert _reason(_queue(tmp_path, [missing])) == readiness.RELEASE_WAIT
    assert git.run_git(repo, "--no-lazy-fetch", "cat-file", "-e", missing, check=False).returncode


@pytest.mark.parametrize("view", ["replace", "grafts"])
def test_publication_is_judged_by_the_committed_parentage(tmp_path: pathlib.Path, view: str) -> None:
    repo = git.init_repository(tmp_path / "repo", initial_branch="main", commit_message="分岐点")
    base = git.git_output(repo, "rev-parse", "HEAD")
    git.run_git(repo, "switch", "-c", "side")
    separate = git.commit_all(repo, "別系統")
    git.run_git(repo, "switch", "main")
    main = git.commit_all(repo, "統合先")
    _publish(repo, "main", main)
    if view == "replace":
        git.run_git(repo, "replace", "--graft", main, base, separate)
    else:
        (repo / ".git" / "info" / "grafts").write_text(f"{main} {base} {separate}\n", encoding="ascii")
        git.run_git(repo, "config", "advice.graftFileDeprecated", "false")
    git.run_git(repo, "merge-base", "--is-ancestor", separate, main)
    assert release_wait.awaits_release(repo, (separate,), base_branch="main")
    assert not release_wait.awaits_release(repo, (base,), base_branch="main")
