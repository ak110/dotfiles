from __future__ import annotations

import os
import pathlib
import subprocess

import check_update_dotfiles_upgrade as upgrade
import pytest


def test_resolve_old_commit_uses_head_timestamp_minus_72_hours(tmp_path: pathlib.Path) -> None:
    calls: list[list[str]] = []

    def runner(arguments, **_kwargs):
        calls.append(arguments)
        output = "1000000\n" if "show" in arguments else "old-oid\n"
        return subprocess.CompletedProcess(arguments, 0, stdout=output, stderr="")

    assert upgrade.resolve_old_commit(tmp_path, "current-oid", runner=runner) == "old-oid"
    assert calls[1][-1] == "refs/remotes/origin/master^{commit}"
    assert calls[2][-5:] == ["rev-list", "--first-parent", "-1", "--before=@740800", "old-oid"]


def test_resolve_old_commit_rejects_missing_history(tmp_path: pathlib.Path) -> None:
    outputs = iter(("1000000\n", "origin-master-oid\n", ""))

    def runner(arguments, **_kwargs):
        return subprocess.CompletedProcess(arguments, 0, stdout=next(outputs), stderr="")

    with pytest.raises(upgrade.UpgradeCheckError, match="値を返さなかった"):
        upgrade.resolve_old_commit(tmp_path, "current-oid", runner=runner)


def test_resolve_old_commit_reports_command_when_process_cannot_start(tmp_path: pathlib.Path) -> None:

    def runner(arguments, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", arguments[0])

    with pytest.raises(upgrade.UpgradeCheckError, match="子プロセスを起動できなかった") as exc_info:
        upgrade.resolve_old_commit(tmp_path, "current-oid", runner=runner)

    expected = ["git", "-C", str(tmp_path), "show", "-s", "--format=%ct", "current-oid"]
    assert repr(expected) in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, FileNotFoundError)


def _dated_commit(repo: pathlib.Path, name: str, timestamp: int) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": f"@{timestamp} +0000",
        "GIT_COMMITTER_DATE": f"@{timestamp} +0000",
    }
    subprocess.run(
        [
            "git",
            "-C",
            repo,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            name,
        ],
        check=True,
        env=env,
    )
    return subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()


@pytest.mark.parametrize("case", ["release-side-parent", "develop-only"])
def test_resolve_old_commit_excludes_unpublished_git_history(tmp_path: pathlib.Path, case: str) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", tmp_path, *args], check=True, capture_output=True)

    git("init", "-q", "-b", "master")
    start = 1_770_000_000
    previous_release = _dated_commit(tmp_path, "published", start)
    git("checkout", "-qb", "release-work")
    _dated_commit(tmp_path, "unpublished release work", start + 600)
    git("checkout", "-q", "master")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "merge", "--no-ff", "--no-commit", "release-work")
    published_tip = _dated_commit(tmp_path, "next publication", start + 1_200)
    git("update-ref", "refs/remotes/origin/master", published_tip)
    if case == "release-side-parent":
        git("checkout", "-qb", "develop", published_tip)
    else:
        git("checkout", "-qb", "develop", previous_release)
        _dated_commit(tmp_path, "unpublished develop work", start + 800)
    current = _dated_commit(tmp_path, "candidate", start + 900 + 72 * 60 * 60)
    assert upgrade.resolve_old_commit(tmp_path, current) == previous_release


def test_resolve_old_commit_requires_origin_master_tracking_ref(tmp_path: pathlib.Path) -> None:
    subprocess.run(["git", "-C", tmp_path, "init", "-q", "-b", "master"], check=True)
    start = 1_770_000_000
    _dated_commit(tmp_path, "old local master", start)
    current = _dated_commit(tmp_path, "candidate", start + 900 + 72 * 60 * 60)
    with pytest.raises(upgrade.UpgradeCheckError, match="git fetch origin"):
        upgrade.resolve_old_commit(tmp_path, current)


@pytest.mark.parametrize("windows_ci", [None, ("push", "ci-candidate/a")])
@pytest.mark.parametrize(
    ("release_age", "merge_age", "shallow"),
    [
        (4, 4, True),
        (30, 4, False),
        # 公開したコミットより日時の古い取り込みを経た祖先は、最近の履歴だけではたどれない。 pyfltr: allow-comment(外部制約)
        (4, 30, False),
    ],
)
def test_shallow_checkout_selects_the_same_release_as_the_full_history(
    tmp_path: pathlib.Path, windows_ci: tuple[str, str] | None, release_age: int, merge_age: int, shallow: bool
) -> None:
    def git(repo: pathlib.Path, *args: str) -> str:
        return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout.strip()

    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    now, day = 1_770_000_000, 24 * 60 * 60
    git(tmp_path, "init", "-q", "-b", "master", str(origin))
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    _dated_commit(origin, "first", now - 60 * day)
    release = _dated_commit(origin, "release", now - release_age * day)
    git(origin, "checkout", "-qb", "ci-candidate/a")
    _dated_commit(origin, "merge", now - merge_age * day)
    current = _dated_commit(origin, "candidate", now)
    git(tmp_path, "clone", "-q", "--depth=1", "--branch=ci-candidate/a", origin.as_uri(), str(checkout))

    assert upgrade.select_old_commit(checkout, current, windows_ci) == release
    assert git(checkout, "rev-parse", "HEAD") == current
    assert git(checkout, "rev-parse", "--is-shallow-repository") == str(shallow).lower()


@pytest.mark.parametrize(
    ("event", "branch", "work"),
    [
        ("push", "fix/a", True),
        ("push", "awi/a", True),
        ("push", "impl/a", True),
        ("push", "master", False),
        ("push", "develop", False),
        ("push", "release/a", False),
        ("push", "ci-candidate/a", False),
        ("pull_request", "fix/a", False),
    ],
)
def test_windows_release_selection(tmp_path: pathlib.Path, event: str, branch: str, work: bool) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", tmp_path, *args], check=True, capture_output=True)

    git("init", "-q", "-b", "master")
    previous = _dated_commit(tmp_path, "previous", 1_770_000_000)
    latest = _dated_commit(tmp_path, "latest", 1_770_000_100)
    git("update-ref", "refs/remotes/origin/master", latest)
    assert upgrade.windows_old_commit(tmp_path, event, branch) == previous
    git("checkout", "-qb", "work", previous)
    current = _dated_commit(tmp_path, "candidate", 1_770_000_200)
    old = upgrade.windows_old_commit(tmp_path, event, branch)
    if work:
        assert old == previous
        upgrade.require_ancestor(tmp_path, old, current)
    else:
        assert old == latest
        with pytest.raises(upgrade.UpgradeCheckError, match="祖先ではない"):
            upgrade.require_ancestor(tmp_path, old, current)
