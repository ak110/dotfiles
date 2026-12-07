import json
import pathlib

import pytest
import yaml

from agent_toolkit._atk import lane
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke, _selection

pytestmark = pytest.mark.usefixtures("own_process_tree")


def test_create_derives_branch_from_integration_worktree(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    data = yaml.safe_load(selected.read_text(encoding="utf-8"))
    data["レーン上限の候補数"] = 1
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

    git_repository.run_git(target, "switch", "process-loop")
    moved = tmp_path / "moved"
    git_repository.run_git(repo, "worktree", "move", str(target), str(moved))
    saved = record_path.read_bytes()
    for owner_args, reason in (
        ((), "既存レーンのrepoまたは統合先が入力と異なる"),
        (("--session-id", "replacement", "--reuse-record", str(record_path)), "再利用するrepoまたは統合先が異なる"),
    ):
        code, _, stderr = _invoke(capsys, "create", "--integration-worktree", str(moved), *fixed, *owner_args)
        assert code == 2 and reason in stderr
        assert record_path.read_bytes() == saved
        assert git_repository.git_output(record["worktree"], "rev-parse", "HEAD") == target_head
    git_repository.run_git(repo, "worktree", "move", str(moved), str(target))
    code, reused, stderr = _invoke(capsys, *create, "--session-id", "replacement", "--reuse-record", str(record_path))
    assert code == 0 and reused["integration_worktree"] == str(target), stderr
    assert not record_path.exists() and pathlib.Path(reused["record_path"]).is_file()


def test_lane_create_reports_multiple_saved_selection_errors_without_resources(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-structure-errors")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    document = {
        "選定": [{"WI": "20261203-100634-001.md", "レーン": "lane-01", "未定義": True}],
        "レーン順序": [],
        "レーン上限の候補数": 1,
        "未知の最上位": 1,
    }
    selected.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    original = selected.read_bytes()
    create = ("create", "--integration-worktree", str(repo), "--selection-file", str(selected), "--lane", "lane-01")
    code, _, stderr = _invoke(capsys, *create)
    assert code == 2
    expected = ("未知の欄: 未知の最上位", "未知の欄: 未定義", "必須の欄がない: 鮮度", "割当先のレーンの記録がない")
    assert all(error in stderr for error in expected), stderr
    assert selected.read_bytes() == original
    assert len(git_repository.git_output(repo, "worktree", "list").splitlines()) == 1
    assert git_repository.git_output(repo, "branch", "--list").splitlines() == ["* main"]
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0 and not listed["records"], stderr


@pytest.mark.parametrize("compact", (False, True))
def test_circulation_bounds_new_slots_but_keeps_existing_worktree(tmp_path, monkeypatch, capsys, compact):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    data: dict[str, object] = (
        {"選定": [], "レーン順序": [], "レーン上限の候補数": 10}
        if compact
        else {
            "選定": [],
            "レーンの所要時間": [],
            "初回配分": {"候補WI": ["20261203-100634-001.md"], "レーン割当": {}, "不可分成分": []},
        }
    )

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
    updated = "レーン上限の候補数" if compact else "追加時の配分"
    additional = {f"20261203-100000-{index:03d}.md": "なし" for index in range(11)}
    data[updated] = 11 if compact else [additional]
    if not compact:
        data["追加WI"] = list(additional)
        data["選定"] = [{"WI": name, "レーン": "なし", "鮮度": {}} for name in additional]
    write()
    code, second, stderr = _invoke(capsys, *create, "lane-20261203-101126-001")
    assert code == 0 and second["display_lane"] == "lane-02", stderr
    del data[updated]
    write()
    code, reused, stderr = _invoke(capsys, *create, "lane-20261203-101126-001")
    assert code == 0 and reused["reused"] and reused["worktree"] == second["worktree"], stderr


@pytest.mark.parametrize("extra", ({}, {"レーン上限の候補数": True}, {"レーン上限の候補数": -1}, {"レーン上限の候補数": "11"}))
def test_compact_selection_without_a_valid_bound_creates_nothing(tmp_path, monkeypatch, capsys, extra):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-no-bound")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    selected.write_text(yaml.safe_dump({"選定": [], "レーン順序": [], **extra}, allow_unicode=True), encoding="utf-8")
    code, _, stderr = _invoke(
        capsys, "create", "--integration-worktree", str(repo), "--selection-file", str(selected), "--lane", "lane-01"
    )
    assert code == 2 and "選定原本からレーン上限を取得できない" in stderr
    assert "元の原本は残し" in stderr and "atk run-script pick-wi-check -- <選定原本> --repair-lane-bound" in stderr
    assert "atk run-script pick-wi-check -- <修復先> --work-dir <対象worktree>" in stderr
    assert "終了0の時だけ使う" in stderr and "--merge" not in stderr
    assert len(git_repository.git_output(repo, "worktree", "list").splitlines()) == 1
    assert git_repository.git_output(repo, "branch", "--list").splitlines() == ["* main"]
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0 and not listed["records"], stderr


@pytest.mark.parametrize("prior", ("absent", "owned_branch", "existing", "transfer_branch"))
def test_old_selected_allocation_keeps_its_id_when_recreated(tmp_path, monkeypatch, capsys, prior):
    monkeypatch.setenv(lane.SESSION_ENV, "owner")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    lane_id = "lane-15"
    data = {
        "選定": [{"WI": "20261203-100634-001.md", "鮮度": {}, "レーン": lane_id, "統合状態": "未統合"}],
        "レーン順序": [{"レーン": lane_id, "統合状態": "未統合"}],
        "レーン上限の候補数": 1,
    }
    selected.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    before = selected.read_bytes()
    fixed = ("--lane", lane_id, "--selection-file", str(selected))
    expected = git_repository.git_output(repo, "rev-parse", "HEAD")
    extra = ()
    source_path = None
    if prior != "absent":
        code, old, stderr = _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", *fixed)
        assert code == 0 and old["display_lane"] == "lane-15", stderr
        area = pathlib.Path(old["worktree"])
        (area / "pending").write_text("未統合の成果\n", encoding="utf-8")
        expected = git_repository.commit_all(area, "保全される成果")
        if prior in {"owned_branch", "transfer_branch"}:
            git_repository.run_git(repo, "worktree", "remove", str(area))
        if prior == "transfer_branch":
            source_path = pathlib.Path(old["record_path"])
            extra = ("--session-id", "replacement", "--reuse-record", str(source_path))

    code, result, stderr = _invoke(capsys, "create", "--integration-worktree", str(repo), *fixed, *extra)
    assert code == 0 and result["lane"] == lane_id, stderr
    assert result["display_lane"] == ("lane-15" if prior == "existing" else "lane-01")
    assert git_repository.git_output(result["worktree"], "rev-parse", "HEAD") == expected
    if source_path is not None:
        assert not source_path.exists()
    assert selected.read_bytes() == before


@pytest.mark.cpu_limit(2.0, reason="実Gitで中断・別割当の統合・元成果の回復までを通す。LinuxのテストCPU実測は0.638秒。")
def test_partial_lane_can_lend_one_slot_to_ci_then_resume(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-target-worktree")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    original, ci = "lane-20261203-100634-001", "lane-20261203-101126-001"
    data = {
        "選定": [
            {"WI": "20261203-100634-001.md", "鮮度": {}, "レーン": original, "統合状態": "統合済み"},
            {"WI": "20261203-100634-002.md", "鮮度": {}, "レーン": original, "統合状態": "未統合"},
        ],
        "レーン順序": [{"レーン": original, "統合状態": "未統合"}],
        "レーン上限の候補数": 2,
    }
    selected.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    before_selection = selected.read_bytes()
    create = ("create", "--integration-worktree", str(repo), "--selection-file", str(selected), "--lane")
    code, first, stderr = _invoke(capsys, *create, original)
    assert code == 0, stderr
    area = pathlib.Path(first["worktree"])
    (area / "pending").write_text("未統合の成果\n", encoding="utf-8")
    pending = git_repository.commit_all(area, "次に続ける成果")
    record = pathlib.Path(first["record_path"])
    info = json.loads(record.read_bytes())
    info["integration"] = {"phase": "finalized"}
    record.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    code, recovered, stderr = _invoke(
        capsys, "recover", "--session-id", "lane-target-worktree", "--lane", original, "--suspend"
    )
    assert code == 0 and recovered["recovered"][0]["head"] == pending, stderr
    assert not area.exists() and record.is_file() and selected.read_bytes() == before_selection
    code, repair, stderr = _invoke(capsys, *create, ci)
    assert code == 0 and repair["worktree"] == str(area) and repair["branch"] != first["branch"], stderr
    code, _, stderr = _invoke(capsys, *create, original)
    assert code == 2 and "空き番号が無い" in stderr
    manifest = tmp_path / "ci-manifest.json"
    manifest.write_text(json.dumps({"plans": [], "wis": [], "verification": []}), encoding="utf-8")
    (area / "ci-repair").write_text("CIの修正\n", encoding="utf-8")
    repaired = git_repository.commit_all(area, "CIを修正する")
    code, integrated, stderr = _invoke(
        capsys,
        "integrate",
        "--record",
        repair["record_path"],
        "--reviewed-head",
        repaired,
        "--manifest",
        str(manifest),
    )
    assert code == 0 and integrated["phase"] == "finalized", stderr
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", ci)
    assert code == 0 and deleted["removed"] == [ci], stderr
    code, resumed, stderr = _invoke(capsys, *create, original)
    assert code == 0 and resumed["branch"] == first["branch"] and resumed["worktree"] == str(area), stderr
    assert git_repository.git_output(area, "rev-parse", "HEAD") == pending
    code, retried, stderr = _invoke(capsys, *create, original)
    assert code == 0 and retried["record_path"] == resumed["record_path"] and retried["worktree"] == str(area), stderr
    assert git_repository.git_output(area, "rev-parse", "HEAD") == pending
    assert selected.read_bytes() == before_selection
