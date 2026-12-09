import json
import pathlib
from types import SimpleNamespace

import pytest
import yaml

from agent_toolkit._atk import config_repositories, config_settings, lane
from agent_toolkit._atk.wi import listing
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke, _selection, allow_lanes


def _candidate_limit(monkeypatch, limit):
    """private-notesの着手可能候補から算出するレーン上限を与え、選定原本による狭めは実装に任せる。  pyfltr: allow-comment"""
    monkeypatch.setattr(listing, "configured_repo_snapshot", lambda *_args, **_kwargs: [SimpleNamespace(lane_limit=limit)])


pytestmark = pytest.mark.usefixtures("own_process_tree")


def test_integration_worktree_limit_counts_candidates_of_registered_upstream_branch(tmp_path, monkeypatch, capsys):
    """系統を登録したリポジトリでは、作業branchでなくupstreamの登録した系統の候補数で上限を算出する。

    作業branchのまま数えると候補が0件になり、上限が1へ下がって2本目以降を作れなかった。  pyfltr: allow-comment
    """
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
    for index in range(1, 4):
        wi = f"2026120{index}-100000-001.md"
        code, record, stderr = _invoke(
            capsys, "create", "--integration-worktree", str(target), "--lane", f"lane-{wi.removesuffix('.md')}", "--wi", wi
        )
        assert code == 0, stderr
        assert record["base_branch"] == "worktree-process-loop" and record["display_lane"] == f"lane-0{index}"
    assert set(counted) == {"develop_x"}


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
    # 統合先の異なる割当は別の登録になり、上限1の番号を占める元の割当を変えない。  pyfltr: allow-comment
    code, _, stderr = _invoke(capsys, "create", "--integration-worktree", str(repo), *fixed)
    assert code == 2 and "空き番号が無い" in stderr
    assert record_path.read_bytes() == saved
    code, reused, stderr = _invoke(capsys, *create)
    assert code == 0 and reused["reused"] and reused["integration_worktree"] == str(target), stderr

    git_repository.run_git(target, "checkout", "--detach")
    saved = record_path.read_bytes()
    code, _, stderr = _invoke(capsys, *create)
    assert code == 2 and "統合先worktreeのbranchを確定できない" in stderr
    assert record_path.read_bytes() == saved

    allow_lanes(monkeypatch, 2)
    explicit = ("create", "--repo", str(repo), "--base-branch", "process-loop", "--lane", "lane-02")
    code, alternate, stderr = _invoke(capsys, *explicit, "--selection-file", str(selected))
    assert code == 0 and alternate["base_branch"] == "process-loop" and "integration_worktree" not in alternate, stderr

    git_repository.run_git(target, "switch", "process-loop")
    moved = tmp_path / "moved"
    git_repository.run_git(repo, "worktree", "move", str(target), str(moved))
    saved = record_path.read_bytes()
    for session_args in ((), ("--session-id", "replacement")):
        code, _, stderr = _invoke(capsys, "create", "--integration-worktree", str(moved), *fixed, *session_args)
        assert code == 2 and "既存レーンのrepoまたは統合先が入力と異なる" in stderr
        assert record_path.read_bytes() == saved
        assert git_repository.git_output(record["worktree"], "rev-parse", "HEAD") == target_head
    git_repository.run_git(repo, "worktree", "move", str(moved), str(target))
    # 作った会話と別の会話も、同じ割当識別子で同じ登録を引き継ぐ。  pyfltr: allow-comment
    code, reused, stderr = _invoke(capsys, *create, "--session-id", "replacement")
    assert code == 0 and reused["reused"] and reused["integration_worktree"] == str(target), stderr
    assert reused["record_path"] == str(record_path) and record_path.is_file()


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
    # 候補から算出した上限2を、選定原本の候補数（上限1）が狭める。  pyfltr: allow-comment
    _candidate_limit(monkeypatch, 2)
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


def test_compact_selection_without_a_bound_uses_the_candidate_limit(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-no-bound")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    selected.write_text(yaml.safe_dump({"選定": [], "レーン順序": []}, allow_unicode=True), encoding="utf-8")
    code, created, stderr = _invoke(
        capsys, "create", "--integration-worktree", str(repo), "--selection-file", str(selected), "--lane", "lane-01"
    )
    assert code == 0 and created["display_lane"] == "lane-01", stderr


@pytest.mark.parametrize("extra", ({"レーン上限の候補数": True}, {"レーン上限の候補数": -1}, {"レーン上限の候補数": "11"}))
def test_compact_selection_with_an_invalid_bound_creates_nothing(tmp_path, monkeypatch, capsys, extra):
    monkeypatch.setenv(lane.SESSION_ENV, "lane-no-bound")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    selected.write_text(yaml.safe_dump({"選定": [], "レーン順序": [], **extra}, allow_unicode=True), encoding="utf-8")
    code, _, stderr = _invoke(
        capsys, "create", "--integration-worktree", str(repo), "--selection-file", str(selected), "--lane", "lane-01"
    )
    assert code == 2 and "選定結果の内容が不正" in stderr and "レーン上限の候補数" in stderr
    assert "pick-wi-check" in stderr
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
        # 上限外の番号は空き番号へ置き、割当識別子は保つ。  pyfltr: allow-comment
        assert code == 0 and old["lane"] == lane_id and old["display_lane"] == "lane-01", stderr
        area = pathlib.Path(old["worktree"])
        (area / "pending").write_text("未統合の成果\n", encoding="utf-8")
        expected = git_repository.commit_all(area, "保全される成果")
        if prior in {"owned_branch", "transfer_branch"}:
            git_repository.run_git(repo, "worktree", "remove", str(area))
        source_path = pathlib.Path(old["record_path"])
        if prior == "transfer_branch":
            # 作った会話と別の会話が、同じ割当識別子で成果を引き継ぐ。  pyfltr: allow-comment
            extra = ("--session-id", "replacement")

    code, result, stderr = _invoke(capsys, "create", "--integration-worktree", str(repo), *fixed, *extra)
    assert code == 0 and result["lane"] == lane_id, stderr
    assert result["display_lane"] == "lane-01"
    assert git_repository.git_output(result["worktree"], "rev-parse", "HEAD") == expected
    if source_path is not None:
        assert result["record_path"] == str(source_path) and source_path.is_file()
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
    code, recovered, stderr = _invoke(capsys, "recover", "--lane", original)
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


_REPO_WI = "20261205-081038-001.md"


def test_repo_below_the_worktree_top_is_rejected_without_resources(tmp_path, monkeypatch, capsys):
    """作業ツリーの配下を`--repo`に渡すと、登録も作業ツリーも作らずに最上位を示して止まる。  pyfltr: allow-comment"""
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
    """bare repoは作業ツリーを持たないため、`--worktree`の作成先と組めば`--repo`に渡せる。  pyfltr: allow-comment"""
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
