"""`worktrees.list_worktrees`が実Gitの登録を、Gitの版によらず元の登録と一致する形で復元することを確かめる。

環境変数`AGENT_TOOLKIT_TEST_GIT`で最低版のGitを指定すると、同じテストを最低版で実行できる
（`agent_toolkit/_testing/isolation.py`）。
"""

import os
import pathlib
import shutil
import subprocess
import sys

import pytest

from agent_toolkit._git import command, worktrees
from agent_toolkit._testing import git_repository

# Windows CIの「Windows境界テスト」（`pytest -m windows`）で、主作業ツリーの判定を実Gitに対して確かめる。
pytestmark = pytest.mark.windows


@pytest.fixture(autouse=True)
def _leaf_git_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(command, "_launch", subprocess.run)


def _porcelain_z(repo: pathlib.Path) -> dict[pathlib.Path, dict[str, str]] | None:
    result = git_repository.run_git(repo, "worktree", "list", "--porcelain", "-z", check=False)
    if result.returncode:
        return None
    entries: dict[pathlib.Path, dict[str, str]] = {}
    current: dict[str, str] = {}
    for field in result.stdout.split("\0"):
        if not field:
            if current:
                entries[pathlib.Path(current.pop("worktree"))] = current
            current = {}
            continue
        name, _, value = field.partition(" ")
        current[name] = value
    return entries


def _summary(entry: worktrees.Worktree) -> dict[str, str]:
    summary: dict[str, str] = {}
    if entry.bare:
        summary["bare"] = ""
    elif entry.detached:
        summary["detached"] = ""
    elif entry.head_ref is not None:
        summary["branch"] = entry.head_ref
    if entry.locked:
        summary["locked"] = ""
    if entry.prunable:
        summary["prunable"] = ""
    return summary


def _assert_matches_git(repo: pathlib.Path, listed: list[worktrees.Worktree]) -> None:
    expected = _porcelain_z(repo)
    if expected is None:
        return
    observed = {entry.path: _summary(entry) for entry in listed}

    normalized = {
        path: {name: (value if name == "branch" else "") for name, value in fields.items() if name != "HEAD"}
        for path, fields in expected.items()
    }
    assert observed == normalized


@pytest.mark.cpu_limit(
    7.0 if sys.platform == "win32" else 3.0,
    reason=(
        "空白・日本語・改行を含むパスとdetached・locked・prunableの"
        + "登録を、元の登録と同じパス・branchで返す。 実境界の最小入力を保持。既存入"
        + "力のWindows CPU観測最大2.32812秒。目的外の仕事を境界で除き、有"
        + "限の予算は増やさずに検証する。"
    ),
)
def test_lists_special_paths_and_states(tmp_path: pathlib.Path) -> None:
    repo = git_repository.init_repository(tmp_path / "主 repo", initial_branch="main", commit_message="初期")
    names = ["with space", "日本語の作業ツリー"]
    if sys.platform != "win32":
        names.append("line\nbreak")
    created: dict[pathlib.Path, str] = {}
    for index, name in enumerate(names):
        path = tmp_path / name
        git_repository.run_git(repo, "worktree", "add", "-b", f"branch-{index}", str(path))
        created[path] = f"branch-{index}"
    detached = tmp_path / "detached tree"
    git_repository.run_git(repo, "worktree", "add", "--detach", str(detached))
    locked = tmp_path / "locked tree"
    git_repository.run_git(repo, "worktree", "add", "-b", "locked-branch", str(locked))
    git_repository.run_git(repo, "worktree", "lock", "--reason", "保持", str(locked))
    prunable = tmp_path / "removed tree"
    git_repository.run_git(repo, "worktree", "add", "-b", "removed-branch", str(prunable))
    shutil.rmtree(prunable)

    for start in (repo, tmp_path / names[0]):
        listed = worktrees.list_worktrees(start)
        by_path = {entry.path.resolve(): entry for entry in listed}
        assert listed[0].path.resolve() == repo.resolve()
        assert listed[0].branch == "main" and not listed[0].bare
        for path, branch in created.items():
            entry = by_path[path.resolve()]
            assert (entry.branch, entry.detached, entry.locked, entry.prunable) == (branch, False, False, False)
        assert by_path[detached.resolve()].detached and by_path[detached.resolve()].branch is None
        assert by_path[locked.resolve()].locked and not by_path[locked.resolve()].prunable
        assert by_path[locked.resolve()].branch == "locked-branch"
        assert by_path[prunable.resolve()].prunable and by_path[prunable.resolve()].branch == "removed-branch"
        assert len(listed) == len(created) + 4
        _assert_matches_git(start, listed)


@pytest.mark.cpu_limit(
    3.0,
    reason=(
        "bareリポジトリの主項目をbareとして返し、そこから作成した"
        + "worktreeのbranchを返す。 実Gitの主/linked/"
        + "bareと特殊パスを照合する最小登録構成。Windows同群CPU最大"
        + "1.234秒。"
    ),
)
def test_lists_bare_repository_and_its_linked_worktree(tmp_path: pathlib.Path) -> None:
    seed = git_repository.init_repository(tmp_path / "seed", initial_branch="main", commit_message="初期")
    bare = tmp_path / "bare.git"
    git_repository.run_git(tmp_path, "clone", "--quiet", "--bare", str(seed), str(bare))
    linked = tmp_path / "linked tree"
    git_repository.run_git(bare, "worktree", "add", "-b", "feature", str(linked))

    for start in (bare, linked):
        listed = worktrees.list_worktrees(start)
        assert listed[0].path.resolve() == bare.resolve()
        assert listed[0].bare and listed[0].branch is None and not listed[0].detached
        assert [(entry.path.resolve(), entry.branch) for entry in listed[1:]] == [(linked.resolve(), "feature")]
        _assert_matches_git(start, listed)


@pytest.mark.cpu_limit(
    3.0,
    reason=(
        "Gitリポジトリでない場所では列挙の失敗を例外で返す。 実Gitの主/"
        + "linked/bareと特殊パスを照合する最小登録構成。Windows"
        + "同群CPU最大1.234秒。"
    ),
)
def test_reports_failure_outside_repository(tmp_path: pathlib.Path) -> None:
    """Gitリポジトリでない場所では列挙の失敗を例外で返す。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(worktrees.WorktreeListError):
        worktrees.list_worktrees(outside)


@pytest.mark.cpu_limit(
    3.0,
    reason=(
        "主作業ツリーと入れ子の登録を区別し、登録外のパスは所属なしとする。 実"
        + "Gitの主/linked/bareと特殊パスを照合する最小登録構成。"
        + "Windows同群CPU最大1.234秒。"
    ),
)
def test_owning_worktree(tmp_path: pathlib.Path) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期")
    nested = repo / ".claude/worktrees/nested"
    git_repository.run_git(repo, "worktree", "add", "-b", "nested", str(nested))
    entries = worktrees.list_worktrees(repo)
    for path, expected in ((repo / "file", repo), (nested / "sub/../file", nested), (tmp_path / "outside", None)):
        owner = worktrees.owning_worktree(path, reversed(entries))
        assert (owner.path.resolve() if owner else None) == expected


@pytest.mark.parametrize(
    ("common_dir", "expected"),
    [
        ("C:/DATA/LOCAL_VC/スライド作成/.git", "C:/DATA/LOCAL_VC/スライド作成"),
        ("/home/user/repo/.git", "/home/user/repo"),
        ("/srv/bare.git", "/srv/bare.git"),
    ],
)
def test_main_worktree_path_strips_git_suffix_in_git_format(common_dir: str, expected: str) -> None:
    """Gitが返す`/`区切りの共通ディレクトリから`.git`を除く。WindowsのPath表現へ変換する前に除くため区切り文字に依存しない。"""
    assert worktrees.main_worktree_path(common_dir) == pathlib.Path(expected)


@pytest.mark.cpu_limit(
    3.0,
    reason=(
        "主・linkedどちらの作業ツリーを起点にしても、列挙した主作業ツリー"
        + "に`.git`が残らず、主ルート直下のファイルが主作業ツリーに属する。"
        + " 実Gitの主/linked/bareと特殊パスを照合する最小登録構成"
        + "。Windows同群CPU最大1.234秒。"
    ),
)
def test_main_worktree_is_listed_without_git_suffix_from_both_starting_points(tmp_path: pathlib.Path) -> None:
    repository = git_repository.init_repository(
        tmp_path / "主 repo", initial_branch="main", files={"CLAUDE.md": "完了報告を省く。\n"}, commit_message="規範を保存"
    )
    nested = repository / ".claude/worktrees/nested"
    git_repository.run_git(repository, "worktree", "add", "-b", "nested", str(nested))
    for start in (repository, nested):
        listed = worktrees.list_worktrees(start)
        assert listed[0].path.resolve() == repository.resolve()
        assert listed[0].path.name != ".git"
        owner = worktrees.owning_worktree((repository / "CLAUDE.md").resolve(), listed)
        assert owner is not None and owner.path.resolve() == repository.resolve()


def test_reftable_registry_uses_git_head_and_preserves_ownership_checks(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "reftable repository"
    repo.mkdir()
    init = git_repository.run_git(repo, "init", "--ref-format=reftable", "--initial-branch=main", check=False)
    if init.returncode == 129 and "ref-format" in init.stderr:
        pytest.skip("Git does not support reftable")
    assert init.returncode == 0, init.stderr
    git_repository.commit_all(repo, "initial")
    linked = tmp_path / "linked tree"
    detached = tmp_path / "detached tree"
    git_repository.run_git(repo, "worktree", "add", "-b", "topic", str(linked))
    git_repository.run_git(repo, "worktree", "add", "--detach", str(detached))
    gitdir = pathlib.Path(git_repository.git_output(linked, "rev-parse", "--absolute-git-dir"))
    pointer = gitdir / "gitdir"
    pointer.write_bytes(pointer.read_bytes().rstrip(b"\r\n") + b"\r\n")
    listed = worktrees.list_worktrees(linked, strict_locations=True)
    assert {entry.path.resolve(): entry.branch for entry in listed} == {
        repo.resolve(): "main",
        linked.resolve(): "topic",
        detached.resolve(): None,
    }
    owner = worktrees.owning_worktree(linked / "example.txt", listed)
    assert owner is not None and owner.branch == "topic"
    other = worktrees.owning_worktree(detached, listed)
    assert other is not None and other.detached and other.branch is None
    assert worktrees.owning_worktree(tmp_path / "unregistered", listed) is None
    _assert_matches_git(linked, listed)

    original_git = worktrees._git_bytes

    def git_without_registered_owner(repo_path: pathlib.Path, args: list[str], timeout: float | None) -> bytes:
        output = original_git(repo_path, args, timeout)
        if args == ["worktree", "list", "--porcelain", "-z"]:
            return output.replace(b"branch refs/heads/topic", b"branch refs/heads/.invalid")
        return output

    monkeypatch.setattr(worktrees, "_git_bytes", git_without_registered_owner)
    with pytest.raises(worktrees.WorktreeListError, match="Invalid Git worktree HEAD"):
        worktrees.list_worktrees(linked, strict_locations=True)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows paths cannot contain carriage returns")
def test_reftable_preserves_raw_posix_worktree_paths(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / os.fsdecode(b"main\r\xff")
    repo.mkdir()
    init = git_repository.run_git(repo, "init", "--ref-format=reftable", "--initial-branch=main", check=False)
    if init.returncode == 129 and "ref-format" in init.stderr:
        pytest.skip("Git does not support reftable")
    assert init.returncode == 0, init.stderr
    git_repository.commit_all(repo, "initial")
    linked = tmp_path / os.fsdecode(b"linked\r\xfe")
    git_repository.run_git(repo, "worktree", "add", "-b", "topic", str(linked))
    listed = worktrees.list_worktrees(linked, strict_locations=True)
    assert {entry.path.resolve(): entry.branch for entry in listed} == {
        repo.resolve(): "main",
        linked.resolve(): "topic",
    }
