"""不要と確定したレーン資源を退避なしで回収し、利用中と共有の資源を保つ契約を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import typing

import pytest

from agent_toolkit._atk import lane_activity, lane_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _create, _create_in, _invoke, _selection

pytestmark = pytest.mark.cpu_limit(3.0, reason="実Gitの隔離したレーン資源を公開CLIで回収・保持する。")


@pytest.fixture(name="idle_lane")
def _idle_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)


def _refs(repo: pathlib.Path) -> set[str]:
    return set(git_repository.git_output(repo, "for-each-ref", "--format=%(refname)").splitlines())


def _leave_content(repo: pathlib.Path, worktree: pathlib.Path, content: str) -> None:
    """回収対象に、生成物・未commitの変更・未統合のcommitのいずれかを置く。  pyfltr: allow-comment"""
    if content == "unmerged":
        (worktree / "lane.txt").write_text("未統合の成果", encoding="utf-8")
        git_repository.commit_all(worktree, "未統合の成果")
    elif content == "dirty":
        (worktree / "unfinished.txt").write_text("未commitの成果", encoding="utf-8")
    else:
        with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
            exclude.write("\n/build/\n")
        (worktree / "build").mkdir()
        (worktree / "build" / "output.bin").write_bytes(b"generated")


def _assert_no_backup(repo: pathlib.Path, before: set[str], branch: str, result: dict[str, typing.Any]) -> None:
    """回収の前後で、退避用のref・stash・複製を作っていないこと。  pyfltr: allow-comment"""
    assert _refs(repo) == before - {f"refs/heads/{branch}"}
    assert git_repository.git_output(repo, "stash", "list") == ""
    saved = pathlib.Path(result["result_path"]).parent
    assert sorted(path.name for path in saved.iterdir()) == ["cleanup-result.json"]


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("content", ["unmerged", "dirty", "generated"])
def test_unintegrated_lane_is_kept_until_discard_and_then_removed_without_backup(tmp_path, monkeypatch, capsys, content):
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, content)
    base = git_repository.git_output(repo, "rev-parse", "main")
    before = _refs(repo)

    # 不要の明示が無い未統合のレーンは、次工程での引継ぎに備えて保持する。  # pyfltr: allow-comment
    code, held, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session")
    assert code == 1 and held["retained"][0]["reason"] == "選定の統合状態が未統合", stderr
    assert worktree.is_dir() and _refs(repo) == before

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")
    assert code == 0 and result["removed"] == ["lane-01"] and result["discard"] is True, stderr
    assert not worktree.exists() and not pathlib.Path(record["record_path"]).exists()
    assert str(worktree) not in git_repository.git_output(repo, "worktree", "list", "--porcelain")
    _assert_no_backup(repo, before, record["branch"], result)
    assert git_repository.git_output(repo, "rev-parse", "main") == base
    assert (repo / ".git").is_dir()


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("content", ["dirty", "generated"])
def test_integrated_lane_is_removed_with_leftover_content_without_backup(tmp_path, monkeypatch, capsys, content):
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, content)
    before = _refs(repo)

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session")

    assert code == 0 and result["removed"] == ["lane-01"], stderr
    assert not worktree.exists()
    _assert_no_backup(repo, before, record["branch"], result)


@pytest.mark.parametrize("guard", ["in-use", "upstream", "locked"])
def test_discard_keeps_in_use_and_shared_resources(tmp_path, monkeypatch, capsys, guard):
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "unfinished.txt").write_text("成果", encoding="utf-8")
    activity = "使用中の担当" if guard == "in-use" else None
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: activity)
    if guard == "upstream":
        git_repository.run_git(repo, "config", f"branch.{record['branch']}.remote", ".")
        git_repository.run_git(repo, "config", f"branch.{record['branch']}.merge", "refs/heads/main")
    if guard == "locked":
        git_repository.run_git(repo, "worktree", "lock", str(worktree))
    before = _refs(repo)

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")

    assert code == 1 and result["retained"], stderr
    expected = {"in-use": "使用中の担当", "upstream": "upstream", "locked": "ロック"}[guard]
    assert expected in result["retained"][0]["reason"]
    assert (worktree / "unfinished.txt").read_text(encoding="utf-8") == "成果"
    assert _refs(repo) == before and pathlib.Path(record["record_path"]).is_file()


def test_discard_requires_an_explicit_target(tmp_path, monkeypatch, capsys):
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)

    code, _result, stderr = _invoke(capsys, "delete", "--discard")

    assert code == 2 and "--session-id" in stderr
    assert pathlib.Path(record["worktree"]).is_dir()


@pytest.mark.usefixtures("idle_lane")
def test_interrupted_discard_resumes_and_leaves_other_owners_alone(tmp_path, monkeypatch, capsys):
    """branch削除の直前で中断しても、同じ処置の再実行で残りだけを回収し、別の所有者の資源を消さない。  pyfltr: allow-comment"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    code, other, stderr = _create_in(capsys, monkeypatch, "other-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, "unmerged")
    original = lane_records.git

    def interrupt_branch_delete(cwd: pathlib.Path, *args: str, **kwargs: typing.Any) -> str:
        if args[:2] == ("branch", "-D"):
            raise OSError("中断")
        return original(cwd, *args, **kwargs)

    monkeypatch.setattr(lane_records, "git", interrupt_branch_delete)
    code, interrupted, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")
    assert code == 1 and interrupted["retained"], stderr
    assert not worktree.exists() and record["branch"] in lane_records.branches(repo)
    monkeypatch.setattr(lane_records, "git", original)

    code, resumed, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")
    assert code == 0 and resumed["removed"] == ["lane-01"], stderr
    assert record["branch"] not in lane_records.branches(repo)
    assert pathlib.Path(other["worktree"]).is_dir() and pathlib.Path(other["record_path"]).is_file()
    assert other["branch"] in lane_records.branches(repo)


def test_discard_keeps_resource_whose_use_starts_before_removal(tmp_path, monkeypatch, capsys):
    """判定の後、除去の直前に利用が始まった資源は、不要の明示があっても消さない。  pyfltr: allow-comment"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, "dirty")
    observed: list[pathlib.Path] = []

    def start_use_after_first_check(path: pathlib.Path) -> str | None:
        observed.append(path)
        return None if len(observed) == 1 else "利用を始めた担当"

    monkeypatch.setattr(lane_activity, "process_activity", start_use_after_first_check)

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")

    assert code == 1 and "利用を始めた担当" in result["retained"][0]["reason"], stderr
    assert (worktree / "unfinished.txt").is_file() and record["branch"] in lane_records.branches(repo)
