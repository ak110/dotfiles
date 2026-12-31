import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_records
from agent_toolkit._testing import git_repository


def _merge_release(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    with pytest.raises(SystemExit) as ended:
        atk.main(["run-script", "merge-release", "--", *args])
    output = capsys.readouterr()
    assert isinstance(ended.value.code, int)
    return ended.value.code, json.loads(output.out) if output.out.strip() else {}, output.err


def _release_repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="develop", commit_message="初期状態")
    (repo / "version").write_text("1.0.0\n", encoding="utf-8")
    cut = git_repository.commit_all(repo, "リリース候補")
    lane_records.git(repo, "branch", "release/test", cut)
    (repo / "feature").write_text("リリース後の取り込み\n", encoding="utf-8")
    git_repository.commit_all(repo, "リリース中の取り込み")
    lane_records.git(repo, "switch", "--quiet", "release/test")
    (repo / "version").write_text("1.1.0\n", encoding="utf-8")
    release = git_repository.commit_all(repo, "採番")
    lane_records.git(repo, "switch", "--quiet", "develop")
    return repo, release


def test_merge_release_keeps_integrations_and_adds_release(tmp_path, capsys):
    repo, release = _release_repository(tmp_path)
    develop = lane_records.git(repo, "rev-parse", "HEAD")
    arguments = ("--target-worktree", str(repo), "--release-head", release)

    rc, result, stderr = _merge_release(capsys, *arguments)

    assert rc == 0, stderr
    assert result["merged_head"] == lane_records.git(repo, "rev-parse", "HEAD")
    assert lane_records.git(repo, "rev-parse", "HEAD^1", "HEAD^2").splitlines() == [develop, release]
    assert (repo / "version").read_text(encoding="utf-8") == "1.1.0\n"
    assert (repo / "feature").exists()
    rc, again, stderr = _merge_release(capsys, *arguments)
    assert rc == 0, stderr
    assert again == {"merged_head": result["merged_head"], "already_merged": True}


def test_merge_release_refuses_dirty_target_and_leaves_it_unchanged(tmp_path, capsys):
    repo, release = _release_repository(tmp_path)
    develop = lane_records.git(repo, "rev-parse", "HEAD")
    (repo / "feature").write_text("未コミットの変更\n", encoding="utf-8")

    rc, _, stderr = _merge_release(capsys, "--target-worktree", str(repo), "--release-head", release)

    assert rc == 2 and "未コミットまたは未追跡の変更" in stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == develop


@pytest.mark.parametrize("mode", ["release", "upstream", "accepted"])
def test_merge_release_keeps_untracked_files_outside_its_changes(tmp_path, capsys, mode):
    repo, release = _release_repository(tmp_path)
    develop = lane_records.git(repo, "rev-parse", "HEAD")
    options: list[str] = []
    if mode != "release":
        (repo / "added").write_text("次の取り込み\n", encoding="utf-8")
        ahead = git_repository.commit_all(repo, "次の取り込み")
        if mode == "upstream":
            lane_records.git(repo, "reset", "--hard", develop)
            options = ["--upstream-head", ahead]
        else:
            options = ["--upstream-head", develop, "--accepted-head", ahead]
    left = [repo / "o.py", repo / "tools" / "o.py"]
    for path in left:
        path.parent.mkdir(exist_ok=True)
        path.write_text("担当外\n", encoding="utf-8")

    rc, result, stderr = _merge_release(capsys, "--target-worktree", str(repo), "--release-head", release, *options)

    assert rc == 0, stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == result["merged_head"]
    assert (repo / "version").read_text(encoding="utf-8") == "1.1.0\n"
    assert [path.read_text(encoding="utf-8") for path in left] == ["担当外\n"] * 2


@pytest.mark.parametrize("source", ["release", "upstream"])
def test_merge_release_names_untracked_files_it_would_overwrite(tmp_path, capsys, source):
    repo, release = _release_repository(tmp_path)
    develop = lane_records.git(repo, "rev-parse", "HEAD")
    lane_records.git(repo, "switch", "--quiet", "release/test" if source == "release" else "develop")
    (repo / "added.txt").write_text("追加\n", encoding="utf-8")
    added = git_repository.commit_all(repo, "ファイルを追加")
    lane_records.git(repo, "switch", "--quiet", "develop")
    lane_records.git(repo, "reset", "--hard", develop)
    options = ["--release-head", added] if source == "release" else ["--release-head", release, "--upstream-head", added]
    (repo / "added.txt").write_text("書きかけ\n", encoding="utf-8")

    rc, _, stderr = _merge_release(capsys, "--target-worktree", str(repo), *options)

    assert rc == 2 and "added.txt" in stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == develop
    assert (repo / "added.txt").read_text(encoding="utf-8") == "書きかけ\n"


def test_merge_release_aborts_conflict_without_moving_target(tmp_path, capsys):
    repo, release = _release_repository(tmp_path)
    (repo / "version").write_text("1.0.1\n", encoding="utf-8")
    develop = git_repository.commit_all(repo, "developで同じ行を変更")

    rc, _, stderr = _merge_release(capsys, "--target-worktree", str(repo), "--release-head", release)

    assert rc == 2 and "競合" in stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == develop
    assert lane_records.git(repo, "status", "--porcelain") == ""


def test_merge_release_from_published_upstream_pushes_only_returned_oid(tmp_path, capsys):
    repo, release = _release_repository(tmp_path)
    bare = tmp_path / "remote.git"
    lane_records.git(repo, "init", "--bare", str(bare))
    develop = lane_records.git(repo, "rev-parse", "HEAD")
    (repo / "upstream").write_text("公開済み\n", encoding="utf-8")
    upstream = git_repository.commit_all(repo, "上流が先に進んだ")
    lane_records.git(repo, "push", str(bare), f"{upstream}:refs/heads/develop")
    lane_records.git(repo, "switch", "--detach", develop)
    lane_records.git(repo, "branch", "-f", "develop", develop)
    lane_records.git(repo, "switch", "develop")

    rc, result, stderr = _merge_release(
        capsys, "--target-worktree", str(repo), "--release-head", release, "--upstream-head", upstream
    )

    assert rc == 0, stderr
    candidate = result["merged_head"]
    assert lane_records.git(repo, "rev-parse", f"{candidate}^1", f"{candidate}^2").splitlines() == [upstream, release]
    (repo / "unverified").write_text("未検収\n", encoding="utf-8")
    later = git_repository.commit_all(repo, "別レーンの取り込み")
    lane_records.git(repo, "push", str(bare), f"{candidate}:refs/heads/develop")
    assert lane_records.git(bare, "rev-parse", "refs/heads/develop") == candidate
    assert lane_records.git(repo, "rev-parse", "HEAD") == later


def test_merge_release_with_upstream_preserves_local_unpublished_commit(tmp_path, capsys):
    repo, release = _release_repository(tmp_path)
    develop = lane_records.git(repo, "rev-parse", "HEAD")
    upstream = lane_records.git(repo, "rev-parse", "HEAD^")

    rc, _, stderr = _merge_release(
        capsys, "--target-worktree", str(repo), "--release-head", release, "--upstream-head", upstream
    )

    assert rc == 2 and "未公開" in stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == develop
    assert lane_records.git(repo, "status", "--porcelain") == ""


def test_merge_release_conflict_after_fast_forward_keeps_published_base(tmp_path, capsys):
    repo, release = _release_repository(tmp_path)
    lane_records.git(repo, "switch", "-c", "published")
    (repo / "version").write_text("1.0.1\n", encoding="utf-8")
    upstream = git_repository.commit_all(repo, "上流で同じ行を変更")
    lane_records.git(repo, "switch", "develop")

    rc, _, stderr = _merge_release(
        capsys, "--target-worktree", str(repo), "--release-head", release, "--upstream-head", upstream
    )

    assert rc == 2 and "競合" in stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == upstream
    assert lane_records.git(repo, "status", "--porcelain") == ""


def _accepted_integration_repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, list[str], str]:
    repo, release = _release_repository(tmp_path)
    upstream = lane_records.git(repo, "rev-parse", "HEAD")
    (repo / "integration").write_text("未プッシュの取り込み\n", encoding="utf-8")
    accepted = git_repository.commit_all(repo, "委譲元が含めてよいと認めた取り込み")
    arguments = ["--target-worktree", str(repo), "--release-head", release]
    return repo, [*arguments, "--upstream-head", upstream, "--accepted-head", accepted], accepted


def test_merge_release_accepts_head_named_by_owner_ahead_of_upstream(tmp_path, capsys):
    repo, arguments, accepted = _accepted_integration_repository(tmp_path)
    release = arguments[arguments.index("--release-head") + 1]

    rc, result, stderr = _merge_release(capsys, *arguments)

    assert rc == 0, stderr
    parents = lane_records.git(repo, "rev-parse", f"{result['merged_head']}^1", f"{result['merged_head']}^2")
    assert parents.splitlines() == [accepted, release]


def test_merge_release_refuses_head_other_than_accepted(tmp_path, capsys):
    repo, arguments, _ = _accepted_integration_repository(tmp_path)
    (repo / "extra").write_text("指定外の未公開\n", encoding="utf-8")
    extra = git_repository.commit_all(repo, "指定外の取り込み")

    rc, _, stderr = _merge_release(capsys, *arguments)

    assert rc == 2 and "未公開" in stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == extra


def test_merge_release_refuses_accepted_head_after_upstream_advanced(tmp_path, capsys):
    repo, arguments, accepted = _accepted_integration_repository(tmp_path)
    base = arguments[arguments.index("--upstream-head") + 1]
    advanced = lane_records.git(repo, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "他者の公開")
    arguments[arguments.index("--upstream-head") + 1] = advanced

    rc, _, stderr = _merge_release(capsys, *arguments)

    assert rc == 2 and "fast-forward できない" in stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == accepted
