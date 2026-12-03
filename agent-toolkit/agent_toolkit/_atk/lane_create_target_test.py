import pathlib

import yaml

from agent_toolkit._atk import lane
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke, _selection


def test_create_derives_branch_from_integration_worktree(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    data = yaml.safe_load(selected.read_text(encoding="utf-8"))
    data["初回配分"] = {"候補WI": ["20261203-100634-001.md"]}
    selected.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    target = tmp_path / "integration"
    git_repository.run_git(repo, "worktree", "add", "-b", "process-loop", str(target))
    target_head = git_repository.commit_all(target, "統合側の先頭")
    fixed = ("--lane", "lane-01", "--selection-file", str(selected))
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
    assert code == 2 and "既存レーンのrepoまたは統合先が入力と異なる" in stderr
    assert record_path.read_bytes() == saved
    code, reused, stderr = _invoke(capsys, *create)
    assert code == 0 and reused["reused"] and reused["integration_worktree"] == str(target), stderr

    git_repository.run_git(target, "checkout", "--detach")
    saved = record_path.read_bytes()
    code, _, stderr = _invoke(capsys, *create)
    assert code == 2 and "統合先worktreeのbranchを確定できない" in stderr
    assert record_path.read_bytes() == saved

    explicit = ("create", "--repo", str(repo), "--base-branch", "process-loop", "--lane", "lane-02")
    code, alternate, stderr = _invoke(capsys, *explicit, "--selection-file", str(selected))
    assert code == 0 and alternate["base_branch"] == "process-loop" and "integration_worktree" not in alternate, stderr


def test_circulation_bounds_new_slots_but_keeps_existing_worktree(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    data = {"初回配分": {"候補WI": ["20261203-100634-001.md"]}}

    def write():
        selected.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    write()
    create = ("create", "--integration-worktree", str(repo), "--selection-file", str(selected), "--lane")
    code, _, stderr = _invoke(capsys, *create, "lane-02", "--worktree", str(tmp_path / "manual"))
    assert code == 2 and "範囲外" in stderr
    assert not (tmp_path / "manual").exists()
    code, first, stderr = _invoke(capsys, *create, "lane-20261203-100634-001")
    assert code == 0 and first["display_lane"] == "lane-01", stderr
    code, _, stderr = _invoke(capsys, *create, "lane-20261203-101126-001")
    assert code == 2 and "上限1の内側に空き番号が無い" in stderr
    data["追加時の配分"] = [{f"20261203-100000-{index:03d}.md": "なし" for index in range(11)}]
    write()
    code, second, stderr = _invoke(capsys, *create, "lane-20261203-101126-001")
    assert code == 0 and second["display_lane"] == "lane-02", stderr
    del data["追加時の配分"]
    write()
    code, reused, stderr = _invoke(capsys, *create, "lane-20261203-101126-001")
    assert code == 0 and reused["reused"] and reused["worktree"] == second["worktree"], stderr
