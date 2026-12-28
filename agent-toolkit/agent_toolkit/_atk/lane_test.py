from __future__ import annotations

import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys

import pytest

from agent_toolkit._atk import lane, lane_records, managed_temp, worktree_usage
from agent_toolkit._common import session_registry
from agent_toolkit._testing import git_repository, legacy_registry
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_setup,
    prepare_lane_verification,
)
from agent_toolkit._testing.lane_support import (
    _create,
    _create_args,
    _create_in,
    _fixed,
    _invoke,
    allow_lanes,
    hold_leases,
    lane_wi,
    settle,
)

pytestmark = pytest.mark.usefixtures("own_process_tree")

__all__ = ["prepare_lane_verification"]

_LEASED_WI = lane_wi()
_FOLLOWING_WI = "20261023-000001-001.md"


@pytest.fixture(params=["files", "reftable"])
def lane_ref_format(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> str:
    ref_format: str = request.param
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", ref_format)
    return ref_format


@pytest.mark.parametrize("lane_ref_format", ["files"], indirect=True)
@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.766秒。"
)
def test_create_reuses_integrated_resources_then_delete_removes_only_owned_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], lane_ref_format: str
) -> None:
    _check_owned_lane(tmp_path, monkeypatch, capsys, lane_ref_format)


@pytest.mark.parametrize("lane_ref_format", ["reftable"], indirect=True)
@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.766秒。"
)
def test_reftable_lane_ownership(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], lane_ref_format: str
) -> None:
    _check_owned_lane(tmp_path, monkeypatch, capsys, lane_ref_format)


def _check_owned_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], lane_ref_format: str
) -> None:
    repo, first = _create(tmp_path, monkeypatch, capsys)
    if lane_ref_format == "reftable":
        assert git_repository.git_output(repo, "rev-parse", "--show-ref-format") == "reftable"
    assert first["worktree"] == str(_fixed(repo, "lane-01")) and first["managed_temp"] is None

    assert not git_repository.git_output(repo, "status", "--porcelain=v1", "--untracked-files=all")
    foreign = tmp_path / "foreign-worktree"
    git_repository.run_git(repo, "worktree", "add", "-b", "foreign-branch", str(foreign))
    code, reused, stderr = _invoke(
        capsys,
        *_create_args(repo),
    )
    assert code == 0, stderr
    assert reused["reused"] and reused["worktree"] == first["worktree"]
    settle(first)
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"] and not deleted["retained"]
    assert not pathlib.Path(first["worktree"]).exists()
    assert not pathlib.Path(first["record_path"]).exists()
    assert foreign.is_dir() and repo.is_dir()
    branches = git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
    assert first["branch"] not in branches and "foreign-branch" in branches
    assert pathlib.Path(deleted["result_path"]).is_file()
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0, stderr
    assert listed == {"records": [], "errors": []}
    code, repeated, _stderr = _invoke(capsys, "delete")
    assert code == 0 and not repeated["removed"]
    assert repeated["result_path"] != deleted["result_path"]
    assert json.loads(pathlib.Path(deleted["result_path"]).read_text(encoding="utf-8"))["removed"] == ["lane-01"]


@pytest.mark.parametrize("unmerged", [None, "commit", "worktree"])
@pytest.mark.cpu_limit(3.5, reason="マージなしの最終化から再開まで、実Gitで履歴と未保存成果を照合する。")
def test_reopen_after_no_merge_preserves_unmerged_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unmerged: str | None
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    original = git_repository.git_output(worktree, "rev-parse", "HEAD")
    (repo / "accepted.txt").write_text("統合先で保存済み", encoding="utf-8")
    accepted = git_repository.commit_all(repo, "統合先に先行成果を保存")
    code, finalized, stderr = _invoke(capsys, *_integration_args(record, repo, original))
    assert code == 0 and finalized["phase"] == "finalized" and finalized["integrated_head"] == accepted, stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD") == original != accepted

    (repo / "later.txt").write_text("他レーンの後続成果", encoding="utf-8")
    advanced = git_repository.commit_all(repo, "統合先をさらに進める")
    local_file = worktree / "local.txt"
    local_head = original
    if unmerged:
        local_file.write_text("レーンにのみある成果", encoding="utf-8")
        if unmerged == "commit":
            local_head = git_repository.commit_all(worktree, "レーン固有の成果")

    code, reused, stderr = _invoke(capsys, *_create_args(repo, "lane-01", lane_wi(), _FOLLOWING_WI))
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == advanced
    if unmerged:
        assert code == (0 if unmerged == "commit" else 2), stderr
        assert git_repository.git_output(worktree, "rev-parse", "HEAD") == local_head
        assert local_file.read_text(encoding="utf-8") == "レーンにのみある成果"
    else:
        assert code == 0 and reused["reused"] and reused["worktree"] == str(worktree), stderr
        assert git_repository.git_output(worktree, "rev-parse", "HEAD") == advanced
        assert (worktree / "later.txt").read_text(encoding="utf-8") == "他レーンの後続成果"


@pytest.mark.cpu_limit(
    2.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大0.881秒。"
)
def test_fixed_creation_reclaims_missing_previous_resource(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    shutil.rmtree(record["worktree"])
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01")
    assert code == 0 and [entry["lane"] for entry in deleted["missing"]] == ["lane-01"], stderr

    code, created, stderr = _create_in(capsys, monkeypatch, "next-session", repo)

    assert "を実行できない" not in stderr
    assert code == 0, stderr
    assert not created["reused"] and created["worktree"] == record["worktree"]
    assert pathlib.Path(created["worktree"]).is_dir()


@pytest.mark.parametrize("pruned", [False, True], ids=["registered", "pruned"])
@pytest.mark.cpu_limit(2.0, reason="実Gitの作業ツリーの消失とブランチの成果からの再開を、公開CLIで確かめる最小の状態列。")
def test_missing_worktree_is_rebuilt_from_the_lane_commits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pruned: bool
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "result.txt").write_text("コミット済みの成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果")
    shutil.rmtree(worktree)
    if pruned:
        git_repository.run_git(repo, "worktree", "prune", "--expire", "now")

    code, resumed, stderr = _create_in(capsys, monkeypatch, "next-session", repo)

    assert code == 0 and resumed["reused"] and resumed["branch"] == record["branch"], stderr
    assert git_repository.git_output(resumed["worktree"], "rev-parse", "HEAD") == head
    assert (pathlib.Path(resumed["worktree"]) / "result.txt").is_file()


@pytest.mark.cpu_limit(2.0, reason="実Gitの作業ツリーを切り離して失い、公開CLIで作り直すまでを確かめる最小の状態列。")
@pytest.mark.parametrize("extra", [False, True], ids=["on-branch", "only-detached"])
def test_missing_detached_worktree_is_rebuilt_without_losing_commits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra: bool
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "result.txt").write_text("成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果")
    git_repository.run_git(worktree, "checkout", "--quiet", "--detach")
    if extra:
        (worktree / "extra.txt").write_text("ブランチの外\n", encoding="utf-8")
        lost = git_repository.commit_all(worktree, "ブランチの外")
        shutil.rmtree(worktree)
        code, _, stderr = _create_in(capsys, monkeypatch, "next-session", repo)
        assert code == 2 and lost in stderr and f"{record['branch']}-detached" in stderr, stderr
        assert lost in git_repository.git_output(repo, "worktree", "list", "--porcelain"), "示したコミットへの登録を残す"
        git_repository.run_git(repo, "branch", f"{record['branch']}-detached", lost)
    else:
        shutil.rmtree(worktree)

    code, resumed, stderr = _create_in(capsys, monkeypatch, "next-session", repo)

    assert code == 0 and resumed["reused"], stderr
    assert git_repository.git_output(resumed["worktree"], "rev-parse", "HEAD") == head


@pytest.mark.cpu_limit(2.0, reason="実Gitの作業ツリーを別のブランチのまま失い、公開CLIで作り直すまでを確かめる最小の状態列。")
def test_worktree_lost_on_another_branch_is_rebuilt_and_keeps_that_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "result.txt").write_text("成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果")
    git_repository.run_git(worktree, "checkout", "--quiet", "-b", "other")
    (worktree / "extra.txt").write_text("別のブランチ\n", encoding="utf-8")
    other = git_repository.commit_all(worktree, "別のブランチ")
    shutil.rmtree(worktree)

    code, resumed, stderr = _create_in(capsys, monkeypatch, "next-session", repo)

    assert code == 0 and resumed["reused"], stderr
    assert git_repository.git_output(resumed["worktree"], "symbolic-ref", "HEAD") == f"refs/heads/{record['branch']}"
    assert git_repository.git_output(resumed["worktree"], "rev-parse", "HEAD") == head
    assert git_repository.git_output(repo, "rev-parse", "refs/heads/other") == other


@pytest.mark.cpu_limit(1.5, reason="実Gitのブランチごと失った割当の拒否を、公開CLIで確かめる最小の状態列。")
def test_reuse_rejects_record_whose_worktree_and_branch_are_missing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    git_repository.run_git(repo, "worktree", "remove", "--force", record["worktree"])
    git_repository.run_git(repo, "branch", "-D", record["branch"])

    code, _created, stderr = _create_in(capsys, monkeypatch, "next-session", repo)

    assert "を実行できない" not in stderr
    assert code == 2, stderr
    assert "再利用元のworktreeが無い" in stderr
    assert "atk lane delete --lane lane-01" in stderr
    assert pathlib.Path(record["record_path"]).is_file()


def _tracked_procedure(tmp_path: pathlib.Path, commands: dict[str, list[str]]) -> pathlib.Path:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    procedure = repo / "scripts/lane-commands.json"
    procedure.parent.mkdir()
    (repo / ".gitignore").write_text("deps/\n", encoding="utf-8")
    procedure.write_text(json.dumps(commands), encoding="utf-8")
    git_repository.commit_all(repo, "固有手順")
    return repo


def test_new_lane_uses_the_procedure_tracked_at_its_base(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = "import pathlib, sys; pathlib.Path(sys.argv[1], 'deps').mkdir(); pathlib.Path(sys.argv[1], 'deps/a').touch()"
    prepare = [sys.executable, "-c", script, "{worktree}"]
    repo = _tracked_procedure(tmp_path, {"prepare": prepare, "prepare_outputs": ["deps"]})
    (repo / "scripts/lane-commands.json").write_text('{"prepare": ["uncommitted"]}', encoding="utf-8")
    args = (capsys, monkeypatch, "lane-test-session", repo)
    code, created, stderr = _create_in(*args)
    assert code == 0 and created["ready"], stderr
    assert created["commands"]["prepare"] == prepare
    assert created["commands_source"].endswith(":scripts/lane-commands.json")
    prepared = pathlib.Path(created["worktree"], "deps/a")
    assert prepared.is_file()

    prepared.unlink()
    code, resumed, stderr = _create_in(*args)
    assert code == 0 and resumed["reused"] and not prepared.exists(), stderr

    settle(resumed)
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not pathlib.Path(created["worktree"]).exists()


def test_retry_uses_the_procedure_fixed_at_the_base(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _tracked_procedure(tmp_path, {"prepare": [sys.executable, "-c", "raise SystemExit(3)"]})
    args = (capsys, monkeypatch, "lane-test-session", repo)
    code, _created, stderr = _create_in(*args)
    assert code == 2 and "prepare手順が終了3" in stderr
    (repo / "scripts/lane-commands.json").write_text(json.dumps({"prepare": [sys.executable, "-c", "pass"]}), encoding="utf-8")
    git_repository.commit_all(repo, "手順を直す")
    code, resumed, stderr = _create_in(*args)
    assert code == 0 and resumed["ready"] and resumed["reused"], stderr


def test_a_given_procedure_replaces_the_tracked_one(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _tracked_procedure(tmp_path, {"prepare": ["unexpected"]})
    alternate = tmp_path / "alternate.json"
    alternate.write_text(json.dumps({"prepare": [sys.executable, "-c", "pass"]}), encoding="utf-8")
    code, created, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, "--commands-file", str(alternate))
    assert code == 0 and created["ready"] and created["commands_source"] == str(alternate), stderr


@pytest.mark.parametrize("phase", ["create", "prepare"])
@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.905秒。"
)
def test_failed_preparation_recovers_using_the_same_registered_resource(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str
) -> None:
    monkeypatch.setenv(lane.SESSION_ENV, "preparation-session")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    commands = tmp_path / "commands.json"
    commands.write_text(json.dumps({phase: [sys.executable, "-c", "raise SystemExit(3)"]}), encoding="utf-8")
    args = (*_create_args(repo), "--commands-file", str(commands))
    code, _result, stderr = _invoke(capsys, *args)
    assert code == 2 and f"{phase}手順が終了3" in stderr
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0, stderr
    original = listed["records"][0]["record"]
    assert not original["ready"] and pathlib.Path(original["record_path"]).is_file()
    commands.write_text("{}", encoding="utf-8")
    code, resumed, stderr = _invoke(capsys, *args)
    assert code == 0, stderr
    assert resumed["ready"] and resumed["reused"]
    assert resumed["worktree"] == original["worktree"] and resumed["branch"] == original["branch"]
    settle(resumed)
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    5.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大2.653秒。"
)
def test_interrupted_lane_can_transfer_to_new_session_without_losing_uncommitted_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, original = _create(tmp_path, monkeypatch, capsys)
    settle(original)
    unfinished = pathlib.Path(original["worktree"]) / "unfinished.txt"
    unfinished.write_text("再開する成果", encoding="utf-8")
    monkeypatch.setenv(lane.SESSION_ENV, "resumed-session")
    code, resumed, stderr = _invoke(capsys, *_create_args(repo))
    assert code == 0, stderr
    assert resumed["reused"] and resumed["worktree"] == original["worktree"]
    assert unfinished.read_text(encoding="utf-8") == "再開する成果"
    assert resumed["record_path"] == original["record_path"] and pathlib.Path(resumed["record_path"]).is_file()
    leases = hold_leases(monkeypatch, {_LEASED_WI: "resumed-session"})
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1 and "割当のWIが処理中" in held["retained"][0]["reason"]
    assert unfinished.read_text(encoding="utf-8") == "再開する成果"
    leases.clear()
    git_repository.commit_all(pathlib.Path(resumed["worktree"]), "再開した成果")
    git_repository.run_git(repo, "merge", "--ff-only", resumed["branch"])
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    8.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大4.279秒。"
)
def test_fixed_placement_is_shared_across_sessions_callers_and_recreation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    other = git_repository.init_repository(tmp_path / "other", initial_branch="main", commit_message="初期状態")

    caller = repo / ".claude" / "worktrees" / "process-loop"
    git_repository.run_git(repo, "worktree", "add", "-b", "process-loop", str(caller))
    observed: list[str] = []
    allow_lanes(monkeypatch, 2)
    for session_id, origin in (("session-a", repo), ("session-b", caller), ("session-c", repo)):
        code, created, stderr = _create_in(capsys, monkeypatch, session_id, origin)
        assert code == 0, stderr
        assert created["reused"] == (session_id == "session-c")
        observed.append(created["worktree"])
        if session_id == "session-a":
            settle(created)
            code, deleted, stderr = _invoke(capsys, "delete")
            assert code == 0 and deleted["removed"] == ["lane-01"], stderr

    assert observed == [str(_fixed(repo, "lane-01"))] * 3
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0, stderr
    assert [entry["record"]["lane"] for entry in listed["records"]] == ["lane-01"]
    code, second, stderr = _create_in(capsys, monkeypatch, "session-c", caller, lane_id="lane-02")
    assert code == 0, stderr
    code, foreign, stderr = _create_in(capsys, monkeypatch, "session-other", other)
    assert code == 0, stderr
    assert second["worktree"] == str(_fixed(repo, "lane-02"))
    assert foreign["worktree"] == str(_fixed(other, "lane-01"))
    assert len({observed[0], second["worktree"], foreign["worktree"]}) == 3

    assert not (caller / ".claude" / "worktrees").exists()


@pytest.mark.cpu_limit(
    2.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.122秒。"
)
def test_fixed_placement_keeps_previous_unfinished_resource_and_returns_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    create = ("create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--wi", _LEASED_WI)
    monkeypatch.setenv(lane.SESSION_ENV, "lane-test-session")
    code, original, stderr = _invoke(capsys, *create)
    assert code == 0, stderr
    worktree = pathlib.Path(original["worktree"])
    unfinished = worktree / "unfinished.txt"
    unfinished.write_text("前回の成果", encoding="utf-8")
    leases = hold_leases(monkeypatch, {_LEASED_WI: "lane-test-session"})
    monkeypatch.setenv(lane.SESSION_ENV, "next-session")
    code, _result, stderr = _invoke(capsys, *create)
    assert code == 2
    assert "別の会話が所有して処理中" in stderr and _LEASED_WI in stderr
    assert pathlib.Path(original["record_path"]).is_file() and worktree.is_dir()
    assert unfinished.read_text(encoding="utf-8") == "前回の成果"
    assert sorted(path.name for path in (repo / ".claude" / "worktrees").iterdir()) == ["process-wi-lane-01"]
    leases[_LEASED_WI] = "next-session"
    code, resumed, stderr = _invoke(capsys, *create)
    assert code == 0, stderr
    assert resumed["reused"] and resumed["worktree"] == original["worktree"]
    assert unfinished.read_text(encoding="utf-8") == "前回の成果"


@pytest.mark.cpu_limit(
    6.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大3.193秒。"
)
def test_project_create_procedure_receives_the_fixed_placement(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps({"create": ["git", "-C", "{repo}", "worktree", "add", "--detach", "{worktree}"]}), encoding="utf-8"
    )
    for session_id in ("session-a", "session-b"):
        code, created, stderr = _create_in(capsys, monkeypatch, session_id, repo, "--commands-file", str(commands))
        assert code == 0, stderr
        assert created["worktree"] == str(_fixed(repo, "lane-01"))
        settle(created)
        code, deleted, stderr = _invoke(capsys, "delete")
        assert code == 0 and deleted["removed"] == ["lane-01"], stderr


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "実Gitの固定作成先にある所有不明の成果を、登録せず変更しないことを確認する。"
        "同じ実Git資源群の所有CPU観測と起動数から有限上限を設定する。"
    ),
)
def test_fixed_placement_does_not_overwrite_unregistered_entity(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    unknown = _fixed(repo, "lane-01") / "unknown.txt"
    unknown.parent.mkdir(parents=True)
    unknown.write_text("所有不明", encoding="utf-8")
    code, _result, stderr = _create_in(capsys, monkeypatch, "session-a", repo)
    assert code == 2 and "固定作成先に登録の無い資源がある" in stderr
    assert unknown.read_text(encoding="utf-8") == "所有不明"
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0 and not listed["records"], stderr


@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.916秒。"
)
def test_legacy_managed_temp_lane_is_resumed_and_cleaned_with_its_area(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    area = managed_temp.create_managed_temp("lane-01")
    code, legacy, stderr = _create_in(capsys, monkeypatch, "old-session", repo, "--worktree", str(area / "wt"))
    assert code == 0, stderr
    record_path = pathlib.Path(legacy["record_path"])
    stored = json.loads(record_path.read_text(encoding="utf-8"))
    record_path.write_text(json.dumps(dict(stored, managed_temp=str(area)), ensure_ascii=False) + "\n", encoding="utf-8")
    (pathlib.Path(legacy["worktree"]) / "unfinished.txt").write_text("旧配置の成果", encoding="utf-8")
    code, resumed, stderr = _create_in(capsys, monkeypatch, "new-session", repo, "--worktree", str(area / "wt"))
    assert code == 0, stderr
    assert resumed["worktree"] == legacy["worktree"] and resumed["managed_temp"] == str(area)
    settle(resumed)
    git_repository.commit_all(pathlib.Path(resumed["worktree"]), "旧配置の成果")
    git_repository.run_git(repo, "merge", "--ff-only", resumed["branch"])
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not area.exists()


@pytest.mark.parametrize("remove_exit_code", [0, 7])
@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.cpu_limit(
    4.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大2.323秒。"
)
def test_hook_owned_resource(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    remove_exit_code: int,
    detached: bool,
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    destination = tmp_path / "hook-created"
    script = tmp_path / "hook.py"
    script.write_text(
        "import json,pathlib,subprocess,sys\n"
        "p=json.load(sys.stdin)\n"
        "if p['hook_event_name']=='WorktreeCreate':\n"
        " assert p['name']=='process-wi-lane-01'\n"
        " mode=['--detach'] if sys.argv[3]=='True' else ['-b',p['name']]\n"
        " subprocess.run(['git','worktree','add',*mode,sys.argv[1]],check=True,stdout=sys.stderr)\n"
        " pathlib.Path(sys.argv[1],'hook-result').write_text('フックの成果',encoding='utf-8')\n"
        " print(sys.argv[1])\n"
        "else:\n"
        " assert p['worktree_path']==sys.argv[1]\n"
        " subprocess.run(['git','worktree','remove',sys.argv[1]],check=True)\n"
        " raise SystemExit(int(sys.argv[2]))\n",
        encoding="utf-8",
    )
    argv = [sys.executable, str(script), str(destination), str(remove_exit_code), str(detached)]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    event: [{"hooks": [{"type": "command", "command": command}]}]
                    for event in ("WorktreeCreate", "WorktreeRemove")
                }
            }
        ),
        encoding="utf-8",
    )
    git_repository.commit_all(repo, "フック設定を保存")
    code, record, stderr = _create_in(capsys, monkeypatch, "hook-owner", repo)
    assert code == 0 and record["worktree"] == str(destination), stderr
    diagnostics = pathlib.Path(record["hook_diagnostics"]["WorktreeCreate"])
    assert diagnostics.parent == managed_temp.temp_root_path()
    observed = json.loads((diagnostics / "WorktreeCreate-0.json").read_text(encoding="utf-8"))
    assert observed["exit_code"] == 0 and observed["input"]["session_id"] == "hook-owner"
    assert git_repository.git_output(destination, "symbolic-ref", "--short", "HEAD") == record["branch"]
    assert git_repository.git_output(destination, "rev-parse", "HEAD") == record["initial_head"]
    assert (destination / "hook-result").read_text(encoding="utf-8") == "フックの成果"
    code, reused, stderr = _create_in(capsys, monkeypatch, "hook-owner", repo)
    assert code == 0 and reused["reused"] and reused["worktree"] == str(destination), stderr
    assert reused["ready"] and reused["branch"] == record["branch"]
    _integration_setup(tmp_path, monkeypatch, repo)
    head = git_repository.commit_all(destination, "フックの成果を保存")
    code, integrated, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 0 and integrated["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert (repo / "hook-result").read_text(encoding="utf-8") == "フックの成果"
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not destination.exists() and not pathlib.Path(record["record_path"]).exists()
    assert (diagnostics / "WorktreeCreate-0.json").is_file()


@pytest.mark.parametrize("returned", ["main", "other", "other-detached"])
@pytest.mark.cpu_limit(
    3.0,
    reason=(
        "実フックから返る主作業先/別所有のworktreeで、履歴と未保存成果が変わらない境界を残す。"
        "同じ実Git資源群の所有CPU観測と起動数から有限上限を設定する。"
    ),
)
def test_hook_cannot_adopt_preexisting_worktree(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    returned: str,
    lane_ref_format: str,
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    if lane_ref_format == "reftable":
        assert git_repository.git_output(repo, "rev-parse", "--show-ref-format") == "reftable"
    (repo / "user.txt").write_text("保存済み", encoding="utf-8")
    other = tmp_path / "other"
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir()
    destination = repo if returned == "main" else other
    argv = [sys.executable, "-c", "import sys;print(sys.argv[1])", str(destination)]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    settings.write_text(
        json.dumps({"hooks": {"WorktreeCreate": [{"hooks": [{"type": "command", "command": command}]}]}}),
        encoding="utf-8",
    )
    git_repository.commit_all(repo, "ユーザーの開始バージョンとフック設定")
    mode = ("--detach",) if returned == "other-detached" else ("-b", "other-owner")
    git_repository.run_git(repo, "worktree", "add", *mode, str(other))
    for tree in (repo, other):
        (tree / "user.txt").write_text("未コミットのユーザー成果", encoding="utf-8")
        (tree / "untracked.txt").write_text("未追跡のユーザー成果", encoding="utf-8")
    process = session_registry.owner_process()
    assert process is not None
    legacy_registry.publish(
        "other-writer", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(other), processes=(process,)
    )

    def snapshot() -> list[tuple[str, str, str, bytes, bytes]]:
        return [
            (
                git_repository.git_output(tree, "branch", "--show-current"),
                git_repository.git_output(tree, "rev-parse", "HEAD"),
                git_repository.git_output(tree, "diff", "--binary"),
                (tree / "user.txt").read_bytes(),
                (tree / "untracked.txt").read_bytes(),
            )
            for tree in (repo, other)
        ]

    before = snapshot()
    code, _result, _stderr = _create_in(capsys, monkeypatch, "new-hook-owner", repo)
    assert snapshot() == before
    assert code == 2
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0, stderr
    record = listed["records"][0]["record"]
    assert not record["ready"] and record["worktree"] == str(_fixed(repo, "lane-01"))
    assert pathlib.Path(record["record_path"]).is_file()


@pytest.mark.parametrize(
    "variant",
    [
        "absent",
        "implicit",
        "integrated",
        "unmerged",
        "dirty",
        "busy",
        "replacement",
        "late-replacement",
        "unknown-common",
        "unreadable-registration",
        "missing-base",
        "custom-delete",
    ],
)
@pytest.mark.cpu_limit(3.0, reason="実Gitで統合先だけが消えた後の回収と保持を公開操作で確認する。")
def test_delete_after_integration_worktree_is_removed(tmp_path, monkeypatch, capsys, variant):
    monkeypatch.setattr(worktree_usage, "process_activity", lambda *_args: None)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    target = tmp_path / "integration"
    git_repository.run_git(repo, "worktree", "add", "--detach", str(target))
    marker = tmp_path / "delete-ran"
    extra = ()
    if variant == "custom-delete":
        commands = tmp_path / "commands.json"
        commands.write_text(
            json.dumps({"delete": [sys.executable, "-c", "import pathlib,sys;pathlib.Path(sys.argv[1]).touch()", str(marker)]}),
            encoding="utf-8",
        )
        extra = ("--commands-file", str(commands))
    owner = "lane-test-session"
    code, record, stderr = _create_in(capsys, monkeypatch, owner, target, *extra)
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    settle(record)
    record_path = pathlib.Path(record["record_path"])
    stored = json.loads(record_path.read_text(encoding="utf-8"))
    git_repository.run_git(repo, "worktree", "remove", str(target))
    if variant in {"absent", "implicit"}:
        git_repository.run_git(repo, "worktree", "remove", str(worktree))
        git_repository.run_git(repo, "branch", "-D", record["branch"])
    elif variant == "unmerged":
        (worktree / "unmerged.txt").write_text("残す未取り込み成果", encoding="utf-8")
        git_repository.commit_all(worktree, "残す未取り込み成果")
    elif variant == "dirty":
        (worktree / "notes.txt").write_text("残す変更", encoding="utf-8")
    elif variant == "busy":
        monkeypatch.setattr(worktree_usage, "process_activity", lambda *_args: "使用中の対照")
    elif variant == "replacement":
        git_repository.init_repository(target, initial_branch="main", commit_message="別リポジトリ")
    elif variant == "late-replacement":

        def replace_during_inspection(_worktree, *_args: object):
            git_repository.init_repository(target, initial_branch="main", commit_message="別リポジトリ")
            return None

        monkeypatch.setattr(worktree_usage, "process_activity", replace_during_inspection)
    elif variant == "unknown-common":
        lane_records.save(record_path, {**stored, "common_dir": str(tmp_path / "unknown.git")})
    elif variant == "unreadable-registration":
        (pathlib.Path(stored["common_dir"]) / "worktrees" / worktree.name / "gitdir").unlink()
    elif variant == "missing-base":
        git_repository.run_git(repo, "branch", "-m", "main", "retained-main")

    before = record_path.read_bytes()
    base_head = git_repository.git_output(repo, "rev-parse", "HEAD")
    base_branch = git_repository.git_output(repo, "symbolic-ref", "HEAD")
    delete = () if variant == "implicit" else ("--session-id", owner)
    code, result, stderr = _invoke(capsys, "delete", *delete, "--lane", "lane-01")
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base_head
    assert git_repository.git_output(repo, "symbolic-ref", "HEAD") == base_branch
    assert (repo / ".git").is_dir()
    assert not marker.exists()
    if variant in {"absent", "implicit", "integrated"}:
        assert code == 0, (result, stderr)
        assert result["removed"] == ["lane-01"] and not result["retained"]
        assert [entry["lane"] for entry in result["missing"]] == ([] if variant == "integrated" else ["lane-01"])
        assert not record_path.exists() and not worktree.exists()
        assert record["branch"] not in lane_records.branches(repo)
    else:
        assert code == 1, stderr
        assert not result["removed"] and not result["missing"]
        assert len(result["retained"]) == 1
        expected_reason = {
            "unmerged": "統合先へ含まれない変更",
            "dirty": "未コミットまたは未追跡の変更がある: notes.txt",
            "busy": "使用中の対照",
            "replacement": "Git共通ディレクトリ",
            "late-replacement": "Git共通ディレクトリ",
            "unknown-common": "照会",
            "unreadable-registration": "worktreeの場所を読めない",
            "missing-base": "統合先ブランチ",
            "custom-delete": "delete",
        }[variant]
        assert expected_reason in result["retained"][0]["reason"]
        if variant == "dirty":
            assert (worktree / "notes.txt").read_text(encoding="utf-8") == "残す変更"
        assert record_path.read_bytes() == before
        assert worktree.exists() and record["branch"] in lane_records.branches(repo)
