import json
import pathlib
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import config_repositories, config_settings, lane
from agent_toolkit._atk.wi import listing
from agent_toolkit._common import process_tree
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_support import _invoke, allow_lanes, lane_wi


def _candidate_limit(monkeypatch, limit):
    monkeypatch.setattr(listing, "configured_repo_snapshot", lambda *_args, **_kwargs: [SimpleNamespace(lane_limit=limit)])


pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.mark.parametrize("explicit", [False, True], ids=["integration-worktree", "repo-and-base-branch"])
def test_lane_limit_counts_candidates_of_registered_upstream_branch(tmp_path, monkeypatch, capsys, explicit):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-registered-upstream")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="develop_x", commit_message="初期状態")
    target = tmp_path / "integration"
    git_repository.run_git(repo, "worktree", "add", "-b", "worktree-process-loop", str(target))
    git_repository.run_git(repo, "config", "branch.worktree-process-loop.remote", "origin")
    git_repository.run_git(repo, "config", "branch.worktree-process-loop.merge", "refs/heads/develop_x")
    location = SimpleNamespace(repo_id="example.com/owner/repo", worktree=repo, common_dir=repo / ".git")
    monkeypatch.setattr(config_repositories, "locate", lambda *_args, **_kwargs: location)
    registered = config_repositories.BranchSettings(("develop_x", "next_x"), "develop_x", {})
    monkeypatch.setattr(config_settings, "repository_branch_settings", lambda **_kwargs: {location.repo_id: registered})
    counted = []

    def snapshot(_notes, targets, **_kwargs):
        counted.append(targets[0].branch)
        return [SimpleNamespace(lane_limit=3 if targets[0].branch == "develop_x" else 1)]

    monkeypatch.setattr(listing, "configured_repo_snapshot", snapshot)
    place = (
        ("--repo", str(target), "--base-branch", "worktree-process-loop")
        if explicit
        else ("--integration-worktree", str(target))
    )
    for index in range(1, 4):
        wi = f"2026120{index}-100000-001.md"
        code, record, stderr = _invoke(capsys, "create", *place, "--lane", f"lane-{wi.removesuffix('.md')}", "--wi", wi)
        assert code == 0, stderr
        assert record["base_branch"] == "worktree-process-loop" and record["display_lane"] == f"lane-0{index}"
    assert set(counted) == {"develop_x"}


def test_create_derives_branch_from_integration_worktree(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    target = tmp_path / "integration"
    git_repository.run_git(repo, "worktree", "add", "-b", "process-loop", str(target))
    target_head = git_repository.commit_all(target, "取り込み側の先頭")
    fixed = ("--lane", "lane-01", "--wi", _REPO_WI)
    create = ("create", "--integration-worktree", str(target), *fixed)

    code, _, stderr = _invoke(capsys, *create, "--base-branch", "main")
    assert code == 2 and "併用できない" in stderr
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0 and not listed["records"], stderr

    code, record, stderr = _invoke(capsys, *create)
    assert code == 0, stderr
    assert record["integration_worktree"] == str(target)
    assert record["base_branch"] == "process-loop" and record["initial_head"] == target_head
    record_path = pathlib.Path(record["record_path"])
    saved = record_path.read_bytes()
    code, _, stderr = _invoke(capsys, "create", "--integration-worktree", str(repo), *fixed)
    assert code == 2 and "空き番号が無い" in stderr
    assert record_path.read_bytes() == saved
    code, reused, stderr = _invoke(capsys, *create)
    assert code == 0 and reused["reused"] and reused["integration_worktree"] == str(target), stderr

    git_repository.run_git(target, "checkout", "--detach")
    saved = record_path.read_bytes()
    code, _, stderr = _invoke(capsys, *create)
    assert code == 2 and "統合先worktreeのブランチを確定できない" in stderr
    assert record_path.read_bytes() == saved

    allow_lanes(monkeypatch, 2)
    explicit = ("create", "--repo", str(repo), "--base-branch", "process-loop", "--lane", "lane-02")
    code, alternate, stderr = _invoke(capsys, *explicit, "--wi", lane_wi())
    assert code == 0 and alternate["base_branch"] == "process-loop" and "integration_worktree" not in alternate, stderr

    git_repository.run_git(target, "switch", "process-loop")
    moved = tmp_path / "moved"
    git_repository.run_git(repo, "worktree", "move", str(target), str(moved))
    saved = record_path.read_bytes()
    for session_args in ((), ("--session-id", "replacement")):
        code, _, stderr = _invoke(capsys, "create", "--integration-worktree", str(moved), *fixed, *session_args)
        assert code == 2 and "既存レーンのリポジトリか統合先が入力と異なる" in stderr
        assert record_path.read_bytes() == saved
        assert git_repository.git_output(record["worktree"], "rev-parse", "HEAD") == target_head
    git_repository.run_git(repo, "worktree", "move", str(moved), str(target))
    code, reused, stderr = _invoke(capsys, *create, "--session-id", "replacement")
    assert code == 0 and reused["reused"] and reused["integration_worktree"] == str(target), stderr
    assert reused["record_path"] == str(record_path) and record_path.is_file()


def test_circulation_bounds_new_slots_but_keeps_existing_worktree(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    _candidate_limit(monkeypatch, 1)

    def create(lane_id: str) -> tuple[str, ...]:
        return ("create", "--integration-worktree", str(repo), "--lane", lane_id, "--wi", lane_wi(lane_id))

    code, _, stderr = _invoke(capsys, *create("lane-02"), "--worktree", str(tmp_path / "manual"))
    assert code == 2 and "範囲外" in stderr
    assert not (tmp_path / "manual").exists()
    code, first, stderr = _invoke(capsys, *create("lane-20261203-100634-001"))
    assert code == 0 and first["display_lane"] == "lane-01", stderr
    code, _, stderr = _invoke(capsys, *create("lane-20261203-101126-001"))
    assert code == 2 and "上限1の内側に空き番号が無い" in stderr
    _candidate_limit(monkeypatch, 2)
    code, second, stderr = _invoke(capsys, *create("lane-20261203-101126-001"))
    assert code == 0 and second["display_lane"] == "lane-02", stderr
    _candidate_limit(monkeypatch, 1)
    code, reused, stderr = _invoke(capsys, *create("lane-20261203-101126-001"))
    assert code == 0 and reused["reused"] and reused["worktree"] == second["worktree"], stderr


@pytest.mark.parametrize("prior", ("absent", "owned_branch", "existing", "transfer_branch"))
def test_allocation_beyond_the_limit_keeps_its_id_when_recreated(tmp_path, monkeypatch, capsys, prior):
    monkeypatch.setenv(lane.SESSION_ENV, "owner")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    lane_id = "lane-15"
    fixed = ("--lane", lane_id, "--wi", lane_wi(lane_id))
    expected = git_repository.git_output(repo, "rev-parse", "HEAD")
    extra = ()
    source_path = None
    if prior != "absent":
        code, old, stderr = _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", *fixed)
        assert code == 0 and old["lane"] == lane_id and old["display_lane"] == "lane-01", stderr
        area = pathlib.Path(old["worktree"])
        (area / "pending").write_text("未取り込みの成果\n", encoding="utf-8")
        expected = git_repository.commit_all(area, "保全される成果")
        if prior in {"owned_branch", "transfer_branch"}:
            git_repository.run_git(repo, "worktree", "remove", str(area))
        source_path = pathlib.Path(old["record_path"])
        if prior == "transfer_branch":
            extra = ("--session-id", "replacement")

    code, result, stderr = _invoke(capsys, "create", "--integration-worktree", str(repo), *fixed, *extra)
    assert code == 0 and result["lane"] == lane_id, stderr
    assert result["display_lane"] == "lane-01"
    assert git_repository.git_output(result["worktree"], "rev-parse", "HEAD") == expected
    if source_path is not None:
        assert result["record_path"] == str(source_path) and source_path.is_file()


@pytest.mark.cpu_limit(2.0, reason="実Gitで中断・別割当の取り込み・元成果の回復までを通す。LinuxのテストCPU実測は0.638秒。")
def test_partial_lane_can_lend_one_slot_to_ci_then_resume(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    allow_lanes(monkeypatch, 1)
    original, ci = "lane-20261203-100634-001", "lane-20261203-101126-001"
    done, following = "20261203-100634-001.md", "20261203-100634-002.md"
    base = ("create", "--integration-worktree", str(repo), "--lane")
    resume = (*base, original, "--wi", done, "--wi", following)
    code, first, stderr = _invoke(capsys, *resume)
    assert code == 0, stderr
    area = pathlib.Path(first["worktree"])
    (area / "pending").write_text("未取り込みの成果\n", encoding="utf-8")
    pending = git_repository.commit_all(area, "次に続ける成果")
    record = pathlib.Path(first["record_path"])
    info = json.loads(record.read_bytes())
    info.update(integration={"phase": "finalized"}, processed_wis=[done])
    record.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    code, recovered, stderr = _invoke(capsys, "delete", "--suspend", "--lane", original)
    assert code == 0 and recovered["recovered"][0]["head"] == pending, stderr
    assert not area.exists() and record.is_file()
    code, repair, stderr = _invoke(capsys, *base, ci, "--wi", lane_wi(ci))
    assert code == 0 and repair["worktree"] == str(area) and repair["branch"] != first["branch"], stderr
    code, _, stderr = _invoke(capsys, *resume)
    assert code == 2 and "空き番号が無い" in stderr
    (area / "ci-repair").write_text("CIの修正\n", encoding="utf-8")
    repaired = git_repository.commit_all(area, "CIを修正する")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))
    wi_entry_files.entry_path(tmp_path / "notes", lane_wi(ci), state="adopted").write_text(
        "---\ntype: awi\nstate: adopted\n---\n\n# CIの修正\n", encoding="utf-8"
    )
    code, integrated, stderr = _invoke(
        capsys,
        "submit",
        "--lane",
        repair["lane"],
        "--reviewed-head",
        repaired,
    )
    assert code == 0 and integrated["phase"] == "finalized", stderr
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", ci)
    assert code == 0 and deleted["removed"] == [ci], stderr
    code, resumed, stderr = _invoke(capsys, *resume)
    assert code == 0 and resumed["branch"] == first["branch"] and resumed["worktree"] == str(area), stderr
    assert git_repository.git_output(area, "rev-parse", "HEAD") == pending
    code, retried, stderr = _invoke(capsys, *resume)
    assert code == 0 and retried["record_path"] == resumed["record_path"] and retried["worktree"] == str(area), stderr
    assert git_repository.git_output(area, "rev-parse", "HEAD") == pending


_REPO_WI = "20261205-081038-001.md"


def test_repo_below_the_worktree_top_is_rejected_without_resources(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    (repo / "sub").mkdir()
    before = git_repository.git_output(repo, "worktree", "list", "--porcelain")

    code, _result, stderr = _invoke(
        capsys, "create", "--repo", str(repo / "sub"), "--base-branch", "main", "--lane", "lane-01", "--wi", _REPO_WI
    )

    assert code == 2 and f"--repoに作業ツリーの最上位を指定する: {repo.resolve()}" in stderr
    assert git_repository.git_output(repo, "worktree", "list", "--porcelain") == before
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0 and listed["records"] == [], stderr

    code, created, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--wi", _REPO_WI
    )
    assert code == 0 and pathlib.Path(created["worktree"]).is_dir(), stderr


def test_bare_repository_with_explicit_worktree_is_accepted(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    source = git_repository.init_repository(tmp_path / "source", initial_branch="main", commit_message="初期状態")
    bare = tmp_path / "bare.git"
    git_repository.run_git(tmp_path, "clone", "--bare", "--quiet", str(source), str(bare))
    destination = tmp_path / "lane-worktree"

    code, created, stderr = _invoke(
        capsys,
        "create",
        "--repo",
        str(bare),
        "--base-branch",
        "main",
        "--lane",
        "lane-01",
        "--wi",
        _REPO_WI,
        "--worktree",
        str(destination),
    )

    assert code == 0 and created["worktree"] == str(destination.resolve()) and destination.is_dir(), stderr


def test_create_does_not_blame_the_integration_worktree_when_git_times_out(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-timeout")

    def stalled(command, **_kwargs):
        raise process_tree.CommandTimeoutError(command, 30)

    monkeypatch.setattr(git_command, "_launch", stalled)
    code, _, stderr = _invoke(capsys, "create", "--integration-worktree", str(tmp_path), "--lane", "lane-01", "--wi", _REPO_WI)
    assert code == 2 and "timed out after 30" in stderr and "ブランチを確定できない" not in stderr
